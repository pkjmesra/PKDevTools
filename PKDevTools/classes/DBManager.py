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

try:
    import libsql
except BaseException:  # pragma: no cover
    import os
    if os.environ.get("PKDevTools_Default_Log_Level"):
        from PKDevTools.classes.log import default_logger
        default_logger().debug("Error loading libsql - will use local database only")
    pass
import contextlib
import hmac
import os
import sqlite3
from enum import Enum
from time import sleep

import pyotp

from PKDevTools.classes import Archiver
from PKDevTools.classes.Environment import PKEnvironment
from PKDevTools.classes.log import default_logger
from PKDevTools.classes.PKDateUtilities import PKDateUtilities
from PKDevTools.classes.PKDataCrypto import PKDataCrypto

class LocalOTPCache:
    """Local SQLite cache for OTP generation when Turso DB is unavailable.
    
    This provides a fallback mechanism to generate OTPs for registered users
    even when the remote Turso database is down or unreachable.
    """
    
    _instance = None
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self.db_path = os.path.join(Archiver.get_user_data_dir(), "otp_cache.db")
        self._init_db()
    
    def _init_db(self):
        """Initialize the local SQLite database with required tables."""
        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS user_tokens (
                    userid INTEGER PRIMARY KEY,
                    username TEXT,
                    name TEXT,
                    totptoken TEXT NOT NULL,
                    subscriptionmodel TEXT,
                    last_synced TEXT,
                    lastotp TEXT
                )
            ''')
            conn.commit()
            conn.close()
        except Exception as e:
            default_logger().debug(f"LocalOTPCache: Error initializing DB: {e}", exc_info=True)
    
    def cache_user(self, user):
        """Cache user TOTP token for offline OTP generation.
        
        Args:
            user: PKUser object with totptoken set
        """
        if user is None or user.totptoken is None:
            return
        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute('''
                INSERT OR REPLACE INTO user_tokens 
                (userid, username, name, totptoken, subscriptionmodel, last_synced, lastotp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (
                user.userid,
                user.username,
                user.name,
                user.totptoken,
                user.subscriptionmodel,
                PKDateUtilities.currentDateTime().isoformat(),
                user.lastotp
            ))
            conn.commit()
            conn.close()
            default_logger().debug(f"LocalOTPCache: Cached user {user.userid}")
        except Exception as e:
            default_logger().debug(f"LocalOTPCache: Error caching user: {e}", exc_info=True)
    
    def get_cached_user(self, userid):
        """Retrieve cached user data for offline OTP generation.
        
        Args:
            userid: User ID to look up
            
        Returns:
            dict with user data or None if not found
        """
        try:
            conn = sqlite3.connect(self.db_path)
            cursor = conn.cursor()
            cursor.execute(
                'SELECT userid, username, name, totptoken, subscriptionmodel, lastotp FROM user_tokens WHERE userid = ?',
                (userid,)
            )
            row = cursor.fetchone()
            conn.close()
            if row:
                return {
                    'userid': row[0],
                    'username': row[1],
                    'name': row[2],
                    'totptoken': row[3],
                    'subscriptionmodel': row[4],
                    'lastotp': row[5]
                }
        except Exception as e:
            default_logger().debug(f"LocalOTPCache: Error getting cached user: {e}", exc_info=True)
        return None
    
    def generate_otp_from_cache(self, userid, validityIntervalInSeconds=86400):
        """Generate OTP using cached TOTP token when Turso is unavailable.
        
        Args:
            userid: User ID to generate OTP for
            validityIntervalInSeconds: OTP validity period
            
        Returns:
            tuple: (otp, subscriptionmodel) or (0, None) if not cached
        """
        cached = self.get_cached_user(userid)
        if cached and cached.get('totptoken'):
            try:
                cached_last = cached.get('lastotp')
                if PKDataCrypto.isValidOTPFormat(cached_last):
                    otp = str(cached_last).strip()
                else:
                    otp = PKDataCrypto.generateOTP()
                default_logger().debug(f"LocalOTPCache: Generated OTP for user {userid} from cache")
                return otp, cached.get('subscriptionmodel')
            except Exception as e:
                default_logger().debug(f"LocalOTPCache: Error generating OTP: {e}", exc_info=True)
        return 0, None

    def generate_emergency_otp_with_pdf(self, userid, username=None, validityIntervalInSeconds=86400):
        """Emergency OTP generation for new users when both Turso and cache are unavailable.
        
        This creates a new TOTP token, generates OTP, creates password-protected PDF,
        and commits it to GitHub for the console app to verify.
        
        Args:
            userid: User ID to generate OTP for
            username: Username for the new user
            validityIntervalInSeconds: OTP validity period
            
        Returns:
            tuple: (otp, subscriptionmodel) or (0, None) if failed
        """
        try:
            from PKDevTools.classes.Pikey import PKPikey
            from PKDevTools.classes.Committer import Committer
            
            print(f"[EMERGENCY-OTP] Generating emergency OTP for user {userid}")
            
            # Generate new token & high-entropy alphanumeric OTP for this user
            new_token = pyotp.random_base32()
            otp = PKDataCrypto.generateOTP()
            print(f"[EMERGENCY-OTP] Generated OTP: {otp[:3]}*** for user {userid}")
            
            # Create password-protected PDF
            # After creating the PDF, attempt to commit with retries
            pdf_filename = f"{userid}"
            print(f"[EMERGENCY-OTP] Creating PDF: {pdf_filename}")
            # A free user's PDF still carries a signed claim (plan value 0, valid today): it proves
            # who they are for the console login but grants nothing premium. None without a signing key.
            from PKDevTools.classes import PlanClaim
            freeClaim = PlanClaim.issue(userid, 0, PKDateUtilities.YmdStringFromDate(), [], plan="No_Subscription")
            if freeClaim is None and PlanClaim.publicKey():
                default_logger().warning(f"⚠️ [EMERGENCY-OTP] PK_PLAN_SIGNING_KEY is not set; emergency PDF for {userid} will be unsigned and rejected by clients!")
            if PKPikey.createFile(pdf_filename, otp, str(userid), claim=freeClaim):
                print(f"[EMERGENCY-OTP] Created emergency PDF for user {userid}")
                default_logger().info(f"LocalOTPCache: Created emergency PDF for user {userid}")
                
                # Cache the new token locally for future use
                try:
                    conn = sqlite3.connect(self.db_path)
                    cursor = conn.cursor()
                    cursor.execute('''
                        INSERT OR REPLACE INTO user_tokens 
                        (userid, username, name, totptoken, subscriptionmodel, last_synced, lastotp)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    ''', (
                        userid,
                        username,
                        username,
                        new_token,
                        "Free",  # Default to Free subscription for emergency registration
                        PKDateUtilities.currentDateTime().isoformat(),
                        otp
                    ))
                    conn.commit()
                    conn.close()
                except Exception as cache_err:
                    default_logger().debug(f"LocalOTPCache: Error caching emergency user: {cache_err}")
                
                # Commit PDF to GitHub SubData branch using GitHub API
                try:
                    import os
                    pdf_path = PKPikey.savedFilePath(pdf_filename)
                    
                    # Use SafeGitHubCommitter to commit directly via GitHub API
                    github_token = PKEnvironment().allSecrets.get('CI_PAT') or PKEnvironment().allSecrets.get('GITHUB_TOKEN') or PKEnvironment().allSecrets.get("PKG")
                    if github_token and os.path.exists(pdf_path):
                        from PKDevTools.classes.Committer import SafeGitHubCommitter
                        committer = SafeGitHubCommitter(github_token, "pkjmesra")
                        for attempt in range(2):
                            # Commit the PDF file to SubData branch
                            result = committer.commit_large_binary_file(
                                target_repo="PKScreener",
                                target_branch="SubData",
                                local_file_path=pdf_path,
                                remote_file_path=f"results/Data/{userid}.pdf",
                                commit_message=f"[Emergency-OTP-{userid}-{PKDateUtilities.currentDateTime().strftime('%Y%m%d')}]"
                            )
                            
                            if result.get('success'):
                                default_logger().info(f"LocalOTPCache: Committed emergency PDF for user {userid} to SubData")
                                # Verify the file is actually reachable
                                verify_url = f"https://raw.githubusercontent.com/pkjmesra/PKScreener/SubData/results/Data/{userid}.pdf"
                                import requests
                                for verify_attempt in range(2):
                                    resp = requests.head(verify_url, timeout=10)
                                    if resp.status_code == 200:
                                        default_logger().info(f"[EMERGENCY-OTP] for {userid} PDF verified at {verify_url}")
                                        break
                                    sleep(2)
                                break
                            else:
                                default_logger().warning(f"⚠️ [EMERGENCY-OTP] for {userid} Commit attempt {attempt+1} failed: {result.get('error')}")
                                sleep(3)
                        else:
                            default_logger().warning(f"⚠️ [EMERGENCY-OTP] All commit attempts for {userid} failed – PDF not uploaded")
                            return 0, None
                    else:
                        default_logger().warning(f"⚠️ [EMERGENCY-OTP] No GitHub token available or PDF not found, skipping commit")
                        return 0, None
                except Exception as commit_err:
                    default_logger().error(f"🛑 🛑 🛑 🛑 [EMERGENCY-OTP] LocalOTPCache: Error committing PDF: {commit_err}")
                    return 0, None
                
                return otp, "Free"
            else:
                default_logger().debug(f"LocalOTPCache: Failed to create emergency PDF for user {userid}")
        except Exception as e:
            default_logger().debug(f"LocalOTPCache: Error in emergency OTP generation: {e}", exc_info=True)
        return 0, None


class PKUserModel(Enum):
    """Enumeration representing the field mapping for User model database columns.

    Attributes:
        userid: Primary key identifier for the user
        username: Unique username/login identifier
        name: Full name of the user
        email: User's email address
        mobile: User's mobile number
        otpvaliduntil: Expiration timestamp for OTP validity
        totptoken: Secret token for TOTP generation
        subscriptionmodel: Type of subscription plan
        lastotp: Last generated OTP code
    """

    userid = 0
    username = 1
    name = 2
    email = 3
    mobile = 4
    otpvaliduntil = 5
    totptoken = 6
    subscriptionmodel = 7
    lastotp = 8


class PKScannerJob:
    """Represents a scanner job with associated user subscriptions.

    Attributes:
        scannerId: Unique identifier for the scanner job
        userIds: List of user IDs subscribed to this scanner job
    """

    scannerId = ""
    userIds = []

    @staticmethod
    def scannerJobFromRecord(row):
        """Creates a PKScannerJob instance from a database record.

        Args:
            row: Database row tuple containing (scannerId, semicolon-separated userIds)

        Returns:
            PKScannerJob: Configured scanner job instance

        Example:
            >>> job = PKScannerJob.scannerJobFromRecord(('SCAN1', '123;456;123'))
            >>> job.scannerId
            'SCAN1'
            >>> job.userIds
            ['123', '456']
        """
        scanner = PKScannerJob()
        scanner.scannerId = row[0]
        scanner.userIds = []
        for user in str(row[1]).split(";"):
            scanner.userIds.append(user)
        if len(scanner.userIds) > 0:
            scanner.userIds = list(dict.fromkeys(scanner.userIds))
        return scanner


class PKUser:
    """Data model representing a user in the system.

    Attributes:
        userid: Unique user identifier
        username: Login username
        name: Full name
        email: Email address
        mobile: Mobile number
        otpvaliduntil: OTP expiration timestamp
        totptoken: TOTP secret token
        subscriptionmodel: Subscription type
        lastotp: Last generated OTP
        balance: Account balance for alerts
        scannerJobs: List of subscribed scanner jobs
        customeField: Custom field placeholder
    """

    userid = 0
    username = ""
    name = ""
    email = ""
    mobile = 0
    otpvaliduntil = ""
    totptoken = ""
    subscriptionmodel = ""
    lastotp = ""
    balance = 0
    scannerJobs = []
    customeField = None

    @staticmethod
    def userFromDBRecord(row):
        """Creates a PKUser instance from a full database user record.

        Args:
            row: Database row tuple containing all user fields in PKUserModel order

        Returns:
            PKUser: Configured user instance

        Note:
            Handles rows with fewer than 9 fields by mapping remaining fields to None

        Example:
            >>> user = PKUser.userFromDBRecord((123, 'testuser', ...))
        """
        user = PKUser()
        user.userid = row[0] if len(row) > 0 else None
        if len(row) < 9:
            user.customeField = row[0] if len(row) > 0 else None
        user.username = row[1] if len(row) > 1 else None
        user.name = row[2] if len(row) > 2 else None
        user.email = row[3] if len(row) > 3 else None
        user.mobile = row[4] if len(row) > 4 else None
        user.otpvaliduntil = row[5] if len(row) > 5 else None
        user.totptoken = row[6] if len(row) > 6 else None
        user.subscriptionmodel = row[7] if len(row) > 7 else None
        user.lastotp = row[8] if len(row) > 8 else None
        return user

    @staticmethod
    def payingUserFromDBRecord(row):
        """Creates a PKUser instance from a limited payment-related record.

        Args:
            row: Database row tuple containing (userid, username, subscriptionmodel, balance)

        Returns:
            PKUser: User instance with payment-related fields populated

        Example:
            >>> user = PKUser.payingUserFromDBRecord((123, 'premium_user', 'premium', 100))
        """
        user = PKUser()
        user.userid = row[0] if len(row) > 0 else None
        user.username = row[1] if len(row) > 1 else None
        user.subscriptionmodel = row[2] if len(row) > 2 else None
        user.balance = row[3] if len(row) > 3 else None
        return user

    @staticmethod
    def userFromAlertsRecord(row, user=None):
        """Enriches a user instance with alert subscription data.

        Args:
            row: Database row tuple containing (userid, balance, semicolon-separated scanner jobs)
            user: Optional existing PKUser instance to enrich

        Returns:
            PKUser: User instance with alert data

        Example:
            >>> user = PKUser.userFromAlertsRecord((123, 50, 'SCAN1;SCAN2'))
        """
        if user is None:
            user = PKUser()
            user.userid = row[0]
        user.balance = row[1]
        user.scannerJobs = []
        for job in str(row[2]).split(";"):
            user.scannerJobs.append(str(job).upper())
        if len(user.scannerJobs) > 0:
            user.scannerJobs = list(dict.fromkeys(user.scannerJobs))
        return user


class SubscriptionPlan:
    """Alert subscription plans.

    Per scan:
    DAILY     one scan, valid for the day of purchase only; dropped by the daily reset.
    CREDITS   one scan, no end date: one day's charge is taken from the balance on every
              trading day, and the subscription lapses when the balance can no longer pay.

    All scans (stored under the pseudo scan id ``ALL_SCANS``; every alert the monitor sends):
    ALL_1D / ALL_1W / ALL_1M / ALL_6M / ALL_1Y  valid for 1 / 7 / 30 / 182 / 365 days
              including the day of purchase; kept by the daily reset until their last day.
    """

    DAILY = "DAILY"
    CREDITS = "CREDITS"
    ALL_1D = "ALL_1D"
    ALL_1W = "ALL_1W"
    ALL_1M = "ALL_1M"
    ALL_6M = "ALL_6M"
    ALL_1Y = "ALL_1Y"
    ALL_SCANS_PLANS = (ALL_1D, ALL_1W, ALL_1M, ALL_6M, ALL_1Y)
    ALL = (DAILY, CREDITS) + ALL_SCANS_PLANS  # every valid plan name
    ALL_SCANS = "ALL"  # the scan id all-scans plans are stored under
    VALIDITY_DAYS = {DAILY: 1, ALL_1D: 1, ALL_1W: 7, ALL_1M: 30, ALL_6M: 182, ALL_1Y: 365}

    # Plans whose charge buys one trading day (so "no alert all day" can be refunded at the close).
    ONE_DAY_PLANS = (DAILY, CREDITS, ALL_1D)

    @staticmethod
    def isAllScansPlan(plan):
        return str(plan).upper() in SubscriptionPlan.ALL_SCANS_PLANS

    @staticmethod
    def validUntil(plan, today=None):
        """Last day (YYYY-MM-DD, inclusive) a plan bought on ``today`` is valid; '' = no end date."""
        days = SubscriptionPlan.VALIDITY_DAYS.get(str(plan).upper())
        if days is None:
            return ""
        today = today or PKDateUtilities.YmdStringFromDate()
        return PKDateUtilities.YmdStringFromDate(
            PKDateUtilities.dateFromYmdString(today), n=days - 1)


class DBManager:
    """A database manager class for handling operations with Turso database using libsql."""

    def __init__(self):
        """Initialize the DBManager with connection parameters from environment.

        Reads TDU (Turso Database URL) and TAT (Turso Auth Token) from environment secrets.
        Initializes connection parameters but doesn't establish immediate connection.
        """
        self.libsql_available = False
        self.url = None
        self.token = None
        self.conn = None
        self.sqliteSync = None
        self.sqlitePath = None

        if DBManager.provider() == DBManager.PROVIDER_SQLITE:
            self._initOwnSqlite()
            return

        try:
            # First check if libsql is importable
            import libsql
            self.libsql_available = True
            
            # Then try to get credentials
            local_secrets = PKEnvironment().allSecrets
            self.url = local_secrets.get("TDU")
            self.token = local_secrets.get("TAT")
            
            if not self.url or not self.token:
                print("Turso credentials missing, using local SQLite fallback")
                self.libsql_available = False
                
        except ImportError as e:
            print(f"libsql not available: {e}, using local SQLite fallback")
            self.libsql_available = False
        except Exception as e:
            print(f"Could not init library: {e}")
            default_logger().debug(e, exc_info=True)
            self.libsql_available = False

    sqliteSync = None  # class-level defaults: subclasses/tests may skip __init__
    writeQueue = None
    sqlitePath = None
    PROVIDER_TURSO = "turso"
    PROVIDER_SQLITE = "sqlite"

    PROVIDER_AUTO = "auto"
    _autoProvider = None  # cached result of the one-time Turso probe: "turso" or "sqlite"
    failoverActive = False  # True when Turso was unreachable and the restored SQLite file is serving

    @staticmethod
    def provider():
        """
        Which database backs users/subscriptions: ``turso`` (default, remote libsql) or
        ``sqlite`` (our own SQLite file, synced with the actions-data-download branch).
        Chosen with the PK_DB_PROVIDER environment variable (PKScreener sets it from the
        ``dbProvider`` ini setting unless the variable is already set).

        ``auto`` = Turso while it answers; otherwise an *explicit, logged* failover to the
        SQLite file restored from the encrypted GitHub backup (needs PK_BACKUP_KEY). It never
        fails over to an empty database: without a usable backup it stays on Turso.
        """
        value = os.environ.get("PK_DB_PROVIDER")
        if not value:
            # CI hands settings to the frozen bot through a sourced .env.dev (not exported): honour it too.
            try:
                from PKDevTools.classes.Environment import PKEnvironment
                value = (PKEnvironment().allSecrets or {}).get("PK_DB_PROVIDER")
            except Exception:
                value = None
        value = str(value or "turso").strip().lower().strip("'\"")
        if value == DBManager.PROVIDER_AUTO:
            value = DBManager._resolveAutoProvider()
        return DBManager.PROVIDER_SQLITE if value == DBManager.PROVIDER_SQLITE else DBManager.PROVIDER_TURSO

    @staticmethod
    def _sqliteFilePath():
        return os.environ.get("PK_SQLITE_PATH") or os.path.join(
            Archiver.get_user_data_dir(), "pkscreener_data.db")

    @staticmethod
    def _tursoReachable(timeout=8):
        """True if Turso answers ``SELECT 1`` over HTTPS (needs no libsql, bounded by ``timeout``)."""
        try:
            import requests
            secrets = PKEnvironment().allSecrets or {}
            url = str(os.environ.get("TDU") or secrets.get("TDU") or "").strip().strip("'\"")
            token = str(os.environ.get("TAT") or secrets.get("TAT") or "").strip().strip("'\"")
            if not url or not token:
                return False
            endpoint = url.replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
            r = requests.post(
                endpoint,
                json={"requests": [{"type": "execute", "stmt": {"sql": "SELECT 1"}}, {"type": "close"}]},
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                timeout=timeout,
            )
            return r.status_code == 200 and r.json()["results"][0].get("type") == "ok"
        except Exception as e:
            default_logger().debug(f"Turso probe failed: {e}", exc_info=True)
            return False

    @staticmethod
    def _resolveAutoProvider():
        """One probe per process; a usable restored SQLite is required before failing over."""
        if DBManager._autoProvider is not None:
            return DBManager._autoProvider
        if DBManager._tursoReachable():
            DBManager._autoProvider = DBManager.PROVIDER_TURSO
            return DBManager._autoProvider
        try:
            from PKDevTools.classes.SqliteGitHubSync import SqliteGitHubSync
            path = DBManager._sqliteFilePath()
            usable = os.path.exists(path) or SqliteGitHubSync(path).download()
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)
            usable = False
        if usable:
            DBManager._autoProvider = DBManager.PROVIDER_SQLITE
            DBManager.failoverActive = True
            print("⚠️ Turso is unreachable: FAILED OVER to the SQLite database restored from the "
                  "encrypted backup. Writes are published only by the designated writer (PK_SQLITE_WRITER=1).")
        else:
            DBManager._autoProvider = DBManager.PROVIDER_TURSO
            print("⚠️ Turso is unreachable and no usable encrypted SQLite backup is available "
                  "(PK_BACKUP_KEY missing or backup not found); staying on Turso.")
        return DBManager._autoProvider

    _SQLITE_SCHEMA = (
        """CREATE TABLE IF NOT EXISTS users(
               userid INTEGER PRIMARY KEY, username TEXT, name TEXT, email TEXT, mobile TEXT,
               otpvaliduntil TEXT, totptoken TEXT, subscriptionmodel TEXT, lastotp TEXT)""",
        """CREATE TABLE IF NOT EXISTS alertsubscriptions(
               userId INTEGER PRIMARY KEY, balance REAL DEFAULT 0, scannerJobs TEXT DEFAULT '')""",
        """CREATE TABLE IF NOT EXISTS scannerjobs(scannerId TEXT PRIMARY KEY, users TEXT DEFAULT '')""",
        """CREATE TABLE IF NOT EXISTS alertssummary(userId INTEGER, scannerId TEXT, timestamp TEXT)""",
        """CREATE TABLE IF NOT EXISTS datakeys(
               keyDate TEXT PRIMARY KEY, baseKey TEXT NOT NULL, paidKey TEXT NOT NULL, createdAt TEXT DEFAULT '')""",
        """CREATE TABLE IF NOT EXISTS alertlog(
               id INTEGER PRIMARY KEY AUTOINCREMENT, runDate TEXT, category TEXT, title TEXT,
               generatedAt TEXT, sentAt TEXT, recipient TEXT, symbolCount INTEGER, symbols TEXT)""",
        """CREATE TABLE IF NOT EXISTS planconfig(
               plan TEXT PRIMARY KEY, price REAL, validityDays INTEGER, updatedAt TEXT DEFAULT '')""",
    )

    def _initOwnSqlite(self):
        """Use our own SQLite file: download it from GitHub if missing, create the schema, keep it pushed."""
        from PKDevTools.classes.SqliteGitHubSync import SqliteGitHubSync
        self.libsql_available = False
        self.sqlitePath = DBManager._sqliteFilePath()
        self.sqliteSync = SqliteGitHubSync(self.sqlitePath)
        try:
            self.sqliteSync.download()  # only if the local file does not exist
            conn = self.connection()
            encrypted = self.sqliteSync.encrypted
            if not encrypted or self.sqliteSync.isWriter():
                # Schema changes are published only by the writer; non-writers must not create tables.
                for ddl in DBManager._SQLITE_SCHEMA:
                    conn.execute(ddl)
                conn.commit()
            if encrypted:
                from PKDevTools.classes.SqliteWriteQueue import SqliteWriteQueue
                self.writeQueue = SqliteWriteQueue(self.sqliteSync)
                if self.sqliteSync.isWriter():
                    self.writeQueue.drain(conn)  # apply what the other jobs queued
                else:
                    self.writeQueue.attach(conn)  # capture this job's writes for the writer
            self._afterCommit()
            self.sqliteSync.installShutdownHooks(also=(self.writeQueue.flush,) if self.writeQueue is not None else ())
        except Exception as e:  # pragma: no cover
            print(f"Could not initialise own SQLite database: {e}")
            default_logger().debug(e, exc_info=True)

    def _afterCommit(self):
        """Called after every committed transaction: with our own SQLite, queue an upload."""
        if self.sqliteSync is not None:
            self.sqliteSync.schedulePush()

    def drainWriteQueue(self):
        """Writer only: apply + publish the write queue of the other jobs. Returns statements applied."""
        if self.writeQueue is None or self.conn is None:
            return 0
        return self.writeQueue.drain(self.conn)

    @staticmethod
    def publishAtExit(retries=3, delay=5.0):
        """CI hook for a bot's final step: make sure everything written is on the branch.

        With ``PK_DB_PROVIDER=sqlite`` this restores the branch copy, (as the single writer,
        ``PK_SQLITE_WRITER=1``) applies every queued write of all jobs and publishes, retrying on a
        lost race.  Returns 0 when nothing is left unpublished (or the provider is not sqlite), else 1
        so the workflow fails and does not start the next run on top of unpublished data.
        """
        import time
        if DBManager.provider() != DBManager.PROVIDER_SQLITE:
            return 0
        for attempt in range(1, int(retries) + 1):
            db = None
            try:
                db = DBManager()
                if db.sqliteSync is None or db.conn is None:
                    raise RuntimeError("the SQLite database could not be restored from the branch")
                if db.writeQueue is not None and db.sqliteSync.isWriter():
                    db.drainWriteQueue()
                elif db.writeQueue is not None:
                    db.writeQueue.flush()
                db.close()
                pending = bool(getattr(db.sqliteSync, "_dirty", False)) or bool(
                    getattr(db.writeQueue, "_pending", None))
                if not pending:
                    default_logger().info("SQLite database published")
                    return 0
                raise RuntimeError("changes remain unpublished after the push")
            except Exception as e:
                print(f"publishAtExit attempt {attempt}/{retries} failed: {e}")
                default_logger().debug(e, exc_info=True)
                time.sleep(delay)
        return 1

    def close(self):
        """Flush any pending upload (own SQLite) and close the connection. Safe to call twice."""
        try:
            if self.writeQueue is not None:
                self.writeQueue.flush()
            if self.sqliteSync is not None:
                self.sqliteSync.flush()
            if self.sqlitePath and self.conn is not None:
                self.conn.close()
                self.conn = None
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)

    def shouldSkipLoading(self):
        """Check if libsql is available for database operations.

        Returns:
            bool: True if libsql cannot be imported, False if it can be imported successfully.
        """
        skipLoading = False
        try:
            import libsql
        except Exception as e:  # pragma: no cover
            print(f"Could not load library (shouldSkipLoading):\n{e}")
            skipLoading = True
        return skipLoading

    def connection(self):
        """Establish and return a database connection.

        Creates a new connection if none exists. Uses Turso URL and auth token from initialization.

        Returns:
            libsql.Connection: An active database connection object.
        """
        try:
            if self.sqlitePath:
                if self.conn is None:  # one shared connection, so every commit is ours to observe
                    self.conn = sqlite3.connect(self.sqlitePath, check_same_thread=False, timeout=30)
                return self.conn
            if not self.libsql_available:
                # Use local SQLite instead
                db_path = os.path.join(Archiver.get_user_data_dir(), "local_cache.db")
                self.conn = sqlite3.connect(db_path)
                return self.conn

            if self.conn is None:
                # Connect to remote Turso database using libsql
                import libsql
                self.conn = libsql.connect(database=self.url, auth_token=self.token)
        except Exception as e:
            print(f"Could not establish connection: {e}")
            default_logger().debug(e, exc_info=True)
        return self.conn

    def execute_query(self, query: str, params=None, commit: bool = False):
        """Execute a SQL query with proper error handling and connection management as well as with transaction control.

        Args:
            query (str): The SQL query to execute
            params (tuple, optional): Parameters for parameterized query
            commit: Whether to commit after execution (for writes)

        Returns:
            libsql.Cursor: A cursor object if successful
            None: If execution fails

        Raises:
            RuntimeError: If there's a database error
        """
        try:
            conn = None
            conn = self.connection()
            if conn is None:
                raise RuntimeError("Database connection failed")

            cursor = conn.cursor()

            # Ensure params is always a tuple or None
            if params is not None and not isinstance(params, (tuple, list)):
                params = (params,)

            # Execute with appropriate parameters
            if params:
                result = cursor.execute(query, params)
            else:
                result = cursor.execute(query)
            if commit:
                conn.commit()  # Explicit commit for writes
                self._afterCommit()
            return result

        except Exception as e:
            if conn:
                conn.rollback()  # Revert on error
            # Handle specific libsql errors
            if "panicked at" in str(e):
                raise RuntimeError(
                    "Database operation failed: internal error") from e
            default_logger().debug(f"Database error in query '{query}': {e}", exc_info=True)
            raise RuntimeError(f"Database operation failed: {str(e)}") from e
        finally:
            # Don't close connection here - let the caller manage it
            pass

    def validateOTP(self, userIDOrName, otp, validityIntervalInSeconds=30):
        """Validate a one-time password for a user.

        Args:
            userIDOrName (int/str): User ID or username to validate OTP for
            otp (str): The one-time password to validate
            validityIntervalInSeconds (int): Time window in seconds for OTP validity

        Returns:
            bool: True if OTP is valid, False otherwise

        Example:
            >>> db.validateOTP(123, "123456")
            True
        """
        otp_str = str(otp).strip() if otp is not None else ""
        if not PKDataCrypto.isValidOTPFormat(otp_str):
            return False
        token = ""
        lastOTP = ""
        otpValue = 0
        turso_failed = False
        
        try:
            dbUsers = self.getUserByIDorUsername(userIDOrName)
            if len(dbUsers) > 0:
                token = dbUsers[0].totptoken
                lastOTP = dbUsers[0].lastotp
                if token is not None and otp_str.isdigit():
                    otpValue = str(
                        pyotp.TOTP(
                            token, interval=int(validityIntervalInSeconds)).now()
                    )
            else:
                print(f"Could not locate user: {userIDOrName}")
                turso_failed = True
        except Exception as e:  # pragma: no cover
            print(f"Could not locate user (validateOTP): {userIDOrName}\n{e}")
            default_logger().debug(e, exc_info=True)
            turso_failed = True
        
        # Fallback to local cache when Turso fails
        if turso_failed or (not token and otpValue == 0):
            print(f"Turso unavailable, checking local OTP cache for validation...")
            try:
                cached = LocalOTPCache().get_cached_user(int(userIDOrName) if str(userIDOrName).isdigit() else 0)
                if cached and cached.get('totptoken'):
                    token = cached['totptoken']
                    lastOTP = cached.get('lastotp', '')
                    if otp_str.isdigit():
                        otpValue = str(pyotp.TOTP(token, interval=int(validityIntervalInSeconds)).now())
                    print(f"Found user in local cache, validating OTP...")
            except Exception as cache_e:
                print(f"Local cache lookup failed: {cache_e}")

        isValid = (otpValue == str(otp)) and int(otpValue) > 0
        if not isValid and len(token) > 0:
            last_otp_str = str(lastOTP).strip() if lastOTP is not None else ""
        isValid = bool(
            last_otp_str
            and last_otp_str != "0"
            and hmac.compare_digest(otp_str, last_otp_str)
        )
        if not isValid and otp_str.isdigit():
            isValid = (str(otpValue) == otp_str) and int(otpValue) > 0
        if not isValid and otp_str.isdigit() and token and len(token) > 0:
            isValid = pyotp.TOTP(token, interval=int(validityIntervalInSeconds)).verify(
                otp=otp_str, valid_window=60)
            default_logger().debug(f"User entered OTP: {otp} did not match machine generated OTP: {otpValue} while the DB OTP was: {lastOTP} with local config interval:{validityIntervalInSeconds}")
            if not isValid and len(str(lastOTP)) > 0 and len(str(otp)) > 0:
                isValid = (str(otp) == str(lastOTP)) or (int(otp) == int(lastOTP))
        
        # Final fallback: Try validating OTP from SubData PDF
        # This handles emergency OTP validation when Turso DB was down during OTP generation
        if not isValid and turso_failed:
            try:
                from PKDevTools.classes.Pikey import PKPikey
                print(f"[OTP-VALIDATE] Trying SubData PDF validation for user {userIDOrName}")
                isValid = PKPikey.validateOTPFromSubData(str(userIDOrName), otp_str)
                if isValid:
                    print(f"[OTP-VALIDATE] Successfully validated OTP from SubData PDF")
            except Exception as pdf_e:
                print(f"[OTP-VALIDATE] SubData PDF validation failed: {pdf_e}")
                default_logger().debug(f"SubData PDF validation failed: {pdf_e}", exc_info=True)
        
        return isValid

    def refreshOTPForUser(self, user: PKUser, validityIntervalInSeconds=30):
        """Generate and store a new OTP for the specified user.

        Args:
            user (PKUser): User object to refresh OTP for
            validityIntervalInSeconds (int): Validity window for new OTP

        Returns:
            tuple: (success: bool, otpValue: str) where success indicates DB update status
        """
        otpValue = PKDataCrypto.generateOTP()
        try:
            self.updateOTP(user.userid, otpValue, user.otpvaliduntil)
            return True, otpValue
        except Exception as e:  # pragma: no cover
            print(f"Could not refresh OTP (refreshOTPForUser) for user: {user.userid}: {e}")
            default_logger().debug(e, exc_info=True)
            return False, otpValue

    def getOTP(
        self,
        userID,
        username=None,
        name=None,
        retry=False,
        validityIntervalInSeconds=86400,
    ):
        """Retrieve or generate OTP for a user with fallback creation logic.

        Args:
            userID (int): User ID to get OTP for
            username (str, optional): Username if creating new user
            name (str, optional): Name if creating new user
            retry (bool): Internal flag for retry logic
            validityIntervalInSeconds (int): OTP validity period

        Returns:
            tuple: (otp: str, subscriptionModel: str, subscriptionValidity: str, alertUser: PKUser)
        """
        # Initialize variables to avoid UnboundLocalError
        otpValue = 0
        user = None
        subscriptionModel = None
        subscriptionValidity = None
        turso_succeeded = False
        
        try:
            dbUsers = self.getUserByID(int(userID))
            if len(dbUsers) > 0:
                dbUser = dbUsers[0]
                subscriptionModel = dbUser.subscriptionmodel
                subscriptionValidity = dbUser.otpvaliduntil
                otpStillValid = (
                    dbUser.otpvaliduntil is not None
                    and len(dbUser.otpvaliduntil) > 1
                    and PKDateUtilities.dateFromYmdString(dbUser.otpvaliduntil).date()
                    >= PKDateUtilities.currentDateTime().date()
                )
                hasValidLastOtp = PKDataCrypto.isValidOTPFormat(dbUser.lastotp)
                otpValue = str(dbUser.lastotp).strip() if (otpStillValid and hasValidLastOtp) else otpValue
                if not retry:
                    if len(dbUsers) > 0:
                        token = dbUser.totptoken
                        if token is not None:
                            if not (otpStillValid and hasValidLastOtp):
                                otpValue = PKDataCrypto.generateOTP()
                            # Cache user data for offline fallback
                            turso_succeeded = True
                            LocalOTPCache().cache_user(dbUser)
                        else:
                            user = PKUser.userFromDBRecord(
                                [
                                    userID,
                                    str(username).lower(),
                                    name,
                                    dbUser.email,
                                    dbUser.mobile,
                                    dbUser.otpvaliduntil,
                                    pyotp.random_base32(),
                                    dbUser.subscriptionmodel,
                                    dbUser.lastotp,
                                ]
                            )
                            self.updateUser(user)
                            return self.getOTP(
                                userID, username, name, retry=True)
                    else:
                        user = PKUser.userFromDBRecord(
                            [
                                userID,
                                str(username).lower(),
                                name,
                                None,
                                None,
                                None,
                                pyotp.random_base32(),
                                None,
                                None,
                            ]
                        )
                        if not self.insertUser(user):
                            raise RuntimeError("Insert failed")
                        return self.getOTP(userID, username, name, retry=True)
            else:
                user = PKUser.userFromDBRecord(
                    [
                        userID,
                        str(username).lower(),
                        name,
                        None,
                        None,
                        None,
                        pyotp.random_base32(),
                        None,
                        None,
                    ]
                )
                if not self.insertUser(user):
                    raise RuntimeError("Insert failed")
                return self.getOTP(userID, username, name, retry=True)
        except Exception as e:  # pragma: no cover
            print(f"Could not get OTP (getOTP) for user: {user.userid if user else userID}:{e}")
            default_logger().debug(e, exc_info=True)
            # Fallback to local cache when Turso DB is unavailable
            if not turso_succeeded and otpValue == 0:
                print(f"[OTP-FALLBACK] Turso DB unavailable, trying local OTP cache for user {userID}")
                default_logger().info(f"Turso DB unavailable, trying local OTP cache for user {userID}")
                cached_otp, cached_model = LocalOTPCache().generate_otp_from_cache(
                    userID, validityIntervalInSeconds
                )
                if cached_otp != 0:
                    otpValue = cached_otp
                    subscriptionModel = cached_model
                    print(f"[OTP-FALLBACK] Generated OTP from local cache for user {userID}")
                    default_logger().info(f"Generated OTP from local cache for user {userID}")
                else:
                    # Emergency fallback: Generate new OTP and push PDF for new/uncached users
                    print(f"[OTP-FALLBACK] Cache miss for user {userID}, generating emergency PDF-based OTP")
                    default_logger().info(f"Cache miss for user {userID}, using emergency PDF-based OTP")
                    emergency_otp, emergency_model = LocalOTPCache().generate_emergency_otp_with_pdf(
                        userID, username, validityIntervalInSeconds
                    )
                    if emergency_otp != 0:
                        otpValue = emergency_otp
                        subscriptionModel = emergency_model
                        print(f"[OTP-FALLBACK] Generated emergency OTP with PDF for user {userID}")
                        default_logger().info(f"Generated emergency OTP with PDF for user {userID}")
                    else:
                        print(f"[OTP-FALLBACK] FAILED to generate emergency OTP for user {userID}")

        try:
            self.updateOTP(userID, otpValue)
        except Exception as e:  # pragma: no cover
            print(f"Could not get/update (getOTP) OTP for user: {userID}:{e}")
            default_logger().debug(e, exc_info=True)

        alertUser = self.alertsForUser(userID, user=user)
        return otpValue, subscriptionModel, subscriptionValidity, alertUser

    def getUserByID(self, userID):
        """Retrieve user by their unique ID.

        Args:
            userID (int): The user ID to search for

        Returns:
            list[PKUser]: List of user objects (empty if not found)
        """
        users = []
        try:
            result = self.execute_query(
                "SELECT * FROM users WHERE userid = ?", (userID,)
            )
            if result:
                for row in result.fetchall():
                    users.append(PKUser.userFromDBRecord(row))
                if not users:
                    default_logger().debug(f"User: {userID} not found! Probably needs registration?")
        except Exception as e:  # pragma: no cover
            print(f"Could not find user getUserByID: {userID}:{e}")
            default_logger().debug(e, exc_info=True)
        return users

    def getUserByIDorUsername(self, userIDOrusername):
        """Retrieve user by either ID or username (case-insensitive).

        Args:
            userIDOrusername (int/str): Either user ID or username

        Returns:
            list[PKUser]: List of matching user objects
        """
        users = []
        try:
            try:
                userID = int(userIDOrusername)
                query = "SELECT * FROM users WHERE userid = ?"
                params = (userID,)
            except ValueError:
                query = "SELECT * FROM users WHERE username = ?"
                params = (str(userIDOrusername).lower(),)

            result = self.execute_query(query, params)
            if result:
                for row in result.fetchall():
                    users.append(PKUser.userFromDBRecord(row))
                if not users:
                    default_logger().debug(f"User: {userIDOrusername} not found! Probably needs registration?")
                    print(f"Could not locate user: {userIDOrusername}. Please reach out to the developer!")
                    sleep(3)
        except Exception as e:  # pragma: no cover
            print(f"Could not getUserByIDorUsername UserID: {userIDOrusername}\n{e}")
            default_logger().debug(e, exc_info=True)
        return users

    def insertUser(self, user: PKUser):
        """Insert a new user record into the database.

        Args:
            user (PKUser): User object containing all required fields

        Note:
            Requires userid, username, name, email, mobile, otpvaliduntil,
            totptoken, and subscriptionmodel fields
        """
        try:
            query = """
                INSERT INTO users(userid, username, name, email, mobile, otpvaliduntil, totptoken, subscriptionmodel)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """
            params = (
                user.userid,
                str(user.username).lower(),
                user.name,
                user.email,
                user.mobile,
                user.otpvaliduntil,
                user.totptoken,
                user.subscriptionmodel,
            )

            result = self.execute_query(query, params, commit=True)
            if result and result.rowcount > 0:
                default_logger().debug(f"User: {user.userid} inserted!")
            return result.rowcount == 1
        except Exception as e:  # pragma: no cover
            print(f"Could not insertUser UserID: {user.userid}\n{e}")
            default_logger().debug(e, exc_info=True)
            return False

    def updateUser(self, user: PKUser):
        """Update all fields of an existing user record.

        Args:
            user (PKUser): User object with updated field values

        Note:
            Updates all fields for the user with matching userid
        """
        try:
            query = """
                UPDATE users
                SET username = ?, name = ?, email = ?, mobile = ?,
                    otpvaliduntil = ?, totptoken = ?, subscriptionmodel = ?, lastotp = ?
                WHERE userid = ?
            """
            params = (
                str(user.username).lower(),
                user.name,
                user.email,
                user.mobile,
                user.otpvaliduntil,
                user.totptoken,
                user.subscriptionmodel,
                user.lastotp,
                user.userid,
            )

            result = self.execute_query(query, params, commit=True)
            if result and result.rowcount > 0:
                default_logger().debug(f"User: {user.userid} updated!")
            return result.rowcount == 1
        except Exception as e:  # pragma: no cover
            print(f"Could not updateUser UserID: {user.userid}\n{e}")
            default_logger().debug(e, exc_info=True)
            return False

    def updateOTP(self, userID, otp, otpValidUntilDate=None):
        """Update the OTP and optionally its validity date for a user.

        Args:
            userID (int): User ID to update
            otp (str): New OTP value
            otpValidUntilDate (str, optional): Date string in YYYY-MM-DD format
        """
        try:
            if otpValidUntilDate is None:
                query = "UPDATE users SET lastotp = ? WHERE userid = ?"
                params = (otp, userID)
            else:
                query = (
                    "UPDATE users SET otpvaliduntil = ?, lastotp = ? WHERE userid = ?"
                )
                params = (otpValidUntilDate, otp, userID)

            result = self.execute_query(query, params, commit=True)
            if result and result.rowcount > 0:
                default_logger().debug(f"User: {userID} updated with otp: {otp}!")
            return result.rowcount == 1
        except Exception as e:  # pragma: no cover
            print(f"Could not updateOTP UserID: {userID}\n{e}")
            default_logger().debug(e, exc_info=True)
            return False

    def updateUserModel(self, userID, column: PKUserModel, columnValue=None):
        """Update a specific column for a user.

        Args:
            userID (int): User ID to update
            column (PKUserModel): Enum specifying which column to update
            columnValue: New value for the column (type depends on column)
        """
        try:
            query = f"UPDATE users SET {column.name} = ? WHERE userid = ?"
            params = (columnValue, userID)

            result = self.execute_query(query, params, commit=True)
            if result and result.rowcount > 0:
                default_logger().debug(f"User: {userID} updated with {column.name}: {columnValue}!")
            return result.rowcount == 1
        except Exception as e:  # pragma: no cover
            print(f"Could not updateUserModel UserID: {userID}\n{e}")
            default_logger().debug(e, exc_info=True)
            return False

    def getUsers(self, fieldName=None, where=None):
        """Retrieve users with optional field filtering and WHERE conditions.

        Args:
            fieldName (str, optional): Specific field(s) to retrieve
            where (str, optional): WHERE clause conditions

        Returns:
            list[PKUser]: List of matching user objects
        """
        users = []
        try:
            query = f"SELECT {'*' if fieldName is None else fieldName} FROM users {where if where is not None else ''}"
            result = self.execute_query(query)
            if result:
                for row in result.fetchall():
                    users.append(PKUser.userFromDBRecord(row))
                if not users:
                    default_logger().debug("Users not found!")
        except Exception as e:  # pragma: no cover
            print(f"Could not getUsers\n{e}")
            default_logger().debug(e, exc_info=True)
        return users

    def alertsForUser(self, userID: int, user: PKUser = None):
        """Retrieve alert subscription info for a user.

        Args:
            userID (int): User ID to lookup
            user (PKUser, optional): Existing user object to augment

        Returns:
            PKUser: User object with alert subscription data or None
        """
        try:
            users = []
            query = "SELECT * FROM alertsubscriptions where userId = ?"
            result = self.execute_query(
                query, (userID if user is None else user.userid,)
            )
            if result:
                for row in result.fetchall():
                    users.append(PKUser.userFromAlertsRecord(row, user=user))
                if not users:
                    default_logger().debug("Users not found!")
        except Exception as e:  # pragma: no cover
            print(f"Could not get alertsForUser\n{e}")
            default_logger().debug(e, exc_info=True)
        return users[0] if len(users) > 0 else None

    def scannerJobsWithActiveUsers(self):
        """Retrieve all scanner jobs that have subscribed users.

        Returns:
            list[PKScannerJob]: List of active scanner jobs
        """
        scanners = []
        try:
            result = self.execute_query(
                "SELECT * FROM scannerjobs where users != ''")
            if result:
                for row in result.fetchall():
                    scanners.append(PKScannerJob.scannerJobFromRecord(row))
                if not scanners:
                    default_logger().debug("Scanners not found!")
        except Exception as e:  # pragma: no cover
            print(f"Could not get scannerJobsWithActiveUsers\n{e}")
            default_logger().debug(e, exc_info=True)
        return scanners

    def usersForScannerJobId(self, scannerJobId: str):
        """Get all user IDs subscribed to a specific scanner job.

        Args:
            scannerJobId (str): Scanner job ID (case-insensitive)

        Returns:
            list[int]: List of subscribed user IDs
        """
        scanners = []
        try:
            query = "SELECT * FROM scannerjobs where scannerId = ?"
            result = self.execute_query(query, (str(scannerJobId).upper(),))
            if result:
                for row in result.fetchall():
                    scanners.append(PKScannerJob.scannerJobFromRecord(row))
                if not scanners:
                    default_logger().debug("Scanners not found!")
        except Exception as e:  # pragma: no cover
            print(f"Could not get scannerJobsWithActiveUsers\n{e}")
            default_logger().debug(e, exc_info=True)
        return scanners[0].userIds if len(scanners) > 0 else []

    def updateAlertSubscriptionModel(self, userID, charge: float, scanId: str):
        """Update user's balance and scanner job subscriptions.

        Args:
            userID (int): User ID to update
            charge (float): Amount to deduct from balance
            scanId (str): Scanner job ID to add

        Returns:
            bool: True if update was successful
        """
        success = False
        try:
            query = """
                UPDATE alertsubscriptions
                SET
                    balance = balance - ?,
                    scannerJobs = scannerJobs || ';' || ?
                WHERE userId = ?;
            """
            result = self.execute_query(
    query, (charge, scanId, userID), commit=True)
            if result and result.rowcount > 0:
                default_logger().debug(f"User: {userID} updated with balance and scannerJobs!")
                success = self.topUpScannerJobs(scanId, userID)
        except Exception as e:  # pragma: no cover
            print(f"Could not updateAlertSubscriptionModel UserID: {userID}\n{e}")
            default_logger().debug(e, exc_info=True)
        return success

    def topUpAlertSubscriptionBalance(self, userID, topup: float):
        """Add funds to user's alert subscription balance.

        Args:
            userID (int): User ID to update
            topup (float): Amount to add to balance

        Returns:
            bool: True if operation succeeded
        """
        success = False
        try:
            query = """
                INSERT INTO alertsubscriptions (userId, balance)
                VALUES (?, ?)
                ON CONFLICT(userId) DO UPDATE
                SET balance = balance + excluded.balance;
            """
            result = self.execute_query(query, (userID, topup), commit=True)
            if result and result.rowcount > 0:
                default_logger().debug(f"User: {userID} topped up with balance!")
                success = True
        except Exception as e:  # pragma: no cover
            print(f"Could not topUpAlertSubscriptionBalance UserID: {userID}\n{e}")
            default_logger().debug(e, exc_info=True)
        return success

    def topUpScannerJobs(self, scanId, userID):
        """Subscribe user to a scanner job.

        Args:
            scanId (str): Scanner job ID
            userID (int): User ID to subscribe

        Returns:
            bool: True if subscription succeeded
        """
        success = False
        try:
            query = """
                INSERT INTO scannerjobs (scannerId, users)
                VALUES (?, ?)
                ON CONFLICT(scannerId) DO UPDATE
                SET users = users || ';' || excluded.users;
            """
            result = self.execute_query(query, (scanId, userID), commit=True)
            if result and result.rowcount > 0:
                default_logger().debug(f"User: {userID} added to scanId!")
                success = True
        except Exception as e:  # pragma: no cover
            print(f"Could not topUpScannerJobs UserID: {userID}\n{e}")
            default_logger().debug(e, exc_info=True)
        return success

    def _validUntilFor(self, plan, today):
        """Last valid day of ``plan`` bought on ``today``, honouring the owner's planconfig validityDays."""
        days = None
        try:
            days = (self.getPlanConfig().get(str(plan).upper()) or {}).get("validityDays")
        except Exception:  # pragma: no cover
            pass
        if days and SubscriptionPlan.VALIDITY_DAYS.get(str(plan).upper()) is not None:
            return PKDateUtilities.YmdStringFromDate(PKDateUtilities.dateFromYmdString(today), n=int(days) - 1)
        return SubscriptionPlan.validUntil(plan, today)

    ALERTLOG_RETENTION_MONTHS = 3

    @staticmethod
    def _monthsBefore(ymd, months):
        """'YYYY-MM-DD' that is ``months`` calendar months before ``ymd`` (day clamped to month end)."""
        import calendar
        y, m, d = (int(x) for x in str(ymd)[:10].split("-"))
        m0 = (y * 12 + (m - 1)) - months
        y, m = divmod(m0, 12)
        m += 1
        return f"{y:04d}-{m:02d}-{min(d, calendar.monthrange(y, m)[1]):02d}"

    def purgeOldAlertLog(self, today=None, months=None):
        """Delete ``alertlog`` rows older than ``months`` (default 3) calendar months.

        Runs from the daily reset. Returns the number of rows deleted (0 if the table does not
        exist yet or on any error - the reset must never fail because of housekeeping).
        """
        months = self.ALERTLOG_RETENTION_MONTHS if months is None else months
        cutoff = self._monthsBefore(today or PKDateUtilities.YmdStringFromDate(), months)
        try:
            result = self.execute_query("DELETE FROM alertlog WHERE runDate < ?", (cutoff,), commit=True)
            deleted = result.rowcount if result is not None and result.rowcount and result.rowcount > 0 else 0
            if deleted:
                print(f"{deleted} rows older than {cutoff} deleted from alertlog")
            return deleted
        except Exception as e:  # table not created yet, or transient error
            default_logger().debug(e, exc_info=True)
            return 0

    def resetScannerJobs(self):
        """Clear all scanner jobs and user subscriptions.

        Returns:
            bool: True if both truncation and updates succeeded
        """
        success1 = False
        success2 = False
        try:
            self.refundUnalertedCharges()  # before the one-day plans are dropped below
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)
        try:
            result = self.execute_query("DELETE from scannerjobs", commit=True)
            if result:
                print(f"{result.rowcount} rows deleted from scannerjobs")
                success1 = True
        except Exception as e:  # pragma: no cover
            print(f"Could not deleteScannerJobs \n{e}")
            default_logger().debug(e, exc_info=True)

        try:
            result = self.execute_query(
                "UPDATE alertsubscriptions SET scannerJobs = ''", commit=True
            )
            if result:
                print(f"{result.rowcount} rows updated in alertsubscriptions")
                success2 = True
        except Exception as e:  # pragma: no cover
            print(f"Could not deleteScannerJobs \n{e}")
            default_logger().debug(e, exc_info=True)

        self.purgeOldAlertLog()

        if success1 and success2:
            # Subscriptions that run beyond one day (weekly, monthly, credits) survive the reset:
            # rebuild the view for the next day from what users chose.
            try:
                self.restoreStandingSubscriptions(
                    today=PKDateUtilities.YmdStringFromDate(n=1), charge=False)
            except Exception as e:  # pragma: no cover
                print(f"Could not restore standing subscriptions \n{e}")
                default_logger().debug(e, exc_info=True)

        return success1 and success2

    def removeScannerJob(self, userID, scanId):
        """Unsubscribe user from scanner job and clean up empty jobs.

        Args:
            userID (int): User ID to unsubscribe
            scanId (str): Scanner job ID to remove

        Returns:
            bool: True if all steps completed successfully
        """
        success = False
        try:
            # A cancelled scan must not be restored by the next daily reset.
            if self.ensureSubscriptionSchema():
                self.execute_query(
                    "DELETE FROM standingsubscriptions WHERE userId = ? AND scannerId = ?",
                    (userID, str(scanId).upper()), commit=True)
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)
        try:
            # Step 1: Remove job from user's alertsubscriptions table
            query_alertsubscriptions = """
                UPDATE alertsubscriptions
                SET scannerJobs =
                    CASE
                        WHEN scannerJobs = ? THEN ''
                        ELSE
                            TRIM(
                                REPLACE(
                                    REPLACE(
                                        ';' || scannerJobs || ';',
                                        ';' || ? || ';',
                                        ';'
                                    ),
                                    ';;', ';'
                                ),
                                ';'
                            )
                    END
                WHERE userId = ?;
            """
            result = self.execute_query(
                query_alertsubscriptions, (scanId, scanId, userID), commit=True
            )
            if result and result.rowcount > 0:
                default_logger().debug(f"User: {userID} removed {scanId} from alertsubscriptions!")
                success = True

            if success:
                # Step 2: Remove userId from scannerJobs table
                query_scanner_jobs = """
                    UPDATE scannerJobs
                    SET users =
                        CASE
                            WHEN users = ? THEN ''
                            ELSE
                                TRIM(
                                    REPLACE(
                                        REPLACE(
                                            ';' || users || ';',
                                            ';' || ? || ';',
                                            ';'
                                        ),
                                        ';;', ';'
                                    ),
                                    ';'
                                )
                        END
                    WHERE scannerId = ?;
                """
                result = self.execute_query(
                    query_scanner_jobs, (str(userID), str(userID), scanId), commit=True
                )
                if result and result.rowcount > 0:
                    default_logger().debug(f"User: {userID} removed {scanId} from scannerJobs!")
                    success = True

            if success:
                # Step 3: Delete row from scannerJobs if users column is empty
                query_delete_empty = """
                DELETE FROM scannerJobs WHERE scannerId = ? AND (users IS NULL OR users = '');
                """
                result = self.execute_query(
    query_delete_empty, (scanId,), commit=True)
                if result and result.rowcount > 0:
                    default_logger().debug(f"{scanId} deleted from scannerJobs by User: {userID}!")
                    success = True
        except Exception as e:  # pragma: no cover
            print(f"Could not removeScannerJob: {scanId} for UserID: {userID}\n{e}")
            default_logger().debug(e, exc_info=True)
        return success

    # ------------------------------------------------------------------
    # Standing (multi-day) alert subscriptions
    #
    # ``alertsubscriptions.scannerJobs`` / ``scannerjobs.users`` stay the "active today" view that
    # alert delivery reads. ``standingsubscriptions`` remembers WHAT each user chose and until
    # when, so the daily reset can rebuild the view instead of wiping it.
    # ------------------------------------------------------------------
    _schemaReadyFor = set()  # databases (remote url or 'local') already known to have the table

    def ensureSubscriptionSchema(self):
        """Create the standing subscriptions table if it is missing (never alters existing tables)."""
        key = str(self.url or "local")
        if key in DBManager._schemaReadyFor:
            return True
        try:
            self.execute_query(
                """
                CREATE TABLE IF NOT EXISTS standingsubscriptions (
                    userId INTEGER NOT NULL,
                    scannerId TEXT NOT NULL,
                    plan TEXT NOT NULL,
                    validUntil TEXT DEFAULT '',
                    lastChargedOn TEXT DEFAULT '',
                    price REAL DEFAULT 0,
                    createdOn TEXT DEFAULT '',
                    autoRenew INTEGER DEFAULT 0,
                    chargedAt TEXT DEFAULT '',
                    refunded INTEGER DEFAULT 0,
                    PRIMARY KEY (userId, scannerId)
                )
                """,
                commit=True,
            )
            for column in ("autoRenew INTEGER DEFAULT 0",   # tables created before these existed
                           "chargedAt TEXT DEFAULT ''",     # when the latest charge was taken
                           "refunded INTEGER DEFAULT 0"):   # 1 once that charge was reversed (once only)
                try:
                    self.execute_query(f"ALTER TABLE standingsubscriptions ADD COLUMN {column}", commit=True)
                except Exception:
                    pass  # the column is already there
            DBManager._schemaReadyFor.add(key)
        except Exception as e:  # pragma: no cover
            print(f"Could not ensureSubscriptionSchema\n{e}")
            default_logger().debug(e, exc_info=True)
        return key in DBManager._schemaReadyFor

    _UPSERT_SCANNER_USER = """
        INSERT INTO scannerjobs (scannerId, users) VALUES (?, ?)
        ON CONFLICT(scannerId) DO UPDATE SET users = CASE
            WHEN users IS NULL OR users = '' THEN excluded.users
            WHEN instr(';' || users || ';', ';' || excluded.users || ';') > 0 THEN users
            ELSE users || ';' || excluded.users END
    """
    _ADD_JOB_TO_USER = """
        UPDATE alertsubscriptions SET scannerJobs = CASE
            WHEN scannerJobs IS NULL OR scannerJobs = '' THEN ?
            WHEN instr(';' || scannerJobs || ';', ';' || ? || ';') > 0 THEN scannerJobs
            ELSE scannerJobs || ';' || ? END
        WHERE userId = ?
    """

    def subscribeToScan(self, userID, scanId, charge, plan=SubscriptionPlan.DAILY,
                        today=None, chargedFor=None, autoRenew=False):
        """Charge a user and subscribe them to a scan for a plan, atomically.

        The balance check, the charge, the subscriber registration and the standing record
        are ONE transaction, so a user can never be charged without being subscribed, be
        subscribed without being charged, overdraw the balance, or be charged twice.

        Args:
            userID (int): Subscribing user
            scanId (str): Scan id (stored upper case)
            charge (float): Amount to deduct now
            plan (str): One of SubscriptionPlan.ALL
            today (str, optional): YYYY-MM-DD, defaults to today (IST)
            chargedFor (str, optional): For CREDITS, the trading day this first charge pays
                for (defaults to ``today``); renewals start the day after.
            autoRenew (bool): With any plan: when the validity ends, charge ``charge`` again at the
                next market open and extend the plan by one more term, for as long as the
                balance can pay (CREDITS always renews).

        Returns:
            tuple: (status, balance) where status is one of "SUBSCRIBED",
            "ALREADY_SUBSCRIBED", "INSUFFICIENT_BALANCE", "ERROR".
        """
        plan = str(plan).upper()
        scanId = str(scanId).strip().upper()
        if SubscriptionPlan.isAllScansPlan(plan):
            scanId = SubscriptionPlan.ALL_SCANS
        if plan not in SubscriptionPlan.ALL or not scanId:
            return "ERROR", 0
        today = today or PKDateUtilities.YmdStringFromDate()
        validUntil = self._validUntilFor(plan, today)  # read before the transaction starts
        conn = None
        try:
            if not self.ensureSubscriptionSchema():
                return "ERROR", 0
            conn = self.connection()
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT balance, scannerJobs FROM alertsubscriptions WHERE userId = ?",
                (userID,)).fetchone()
            balance = (row[0] or 0) if row is not None else 0
            jobs = [j.strip().upper() for j in str(row[1] or "").split(";")] if row is not None else []
            standing = cursor.execute(
                "SELECT 1 FROM standingsubscriptions WHERE userId = ? AND scannerId = ?",
                (userID, scanId)).fetchone()
            if scanId in jobs or standing is not None:
                return "ALREADY_SUBSCRIBED", balance
            if scanId != SubscriptionPlan.ALL_SCANS:
                # An active all-scans plan covers unlimited specific scan alerts at ₹ 0 extra charge
                # so the user only receives alerts for scans they explicitly subscribe to.
                allPlan = cursor.execute(
                    "SELECT validUntil FROM standingsubscriptions WHERE userId = ? AND scannerId = ? AND validUntil >= ?",
                    (userID, SubscriptionPlan.ALL_SCANS, today)).fetchone()
                if allPlan is not None:
                    charge = 0
            if charge > 0 and (row is None or balance < charge):
                return "INSUFFICIENT_BALANCE", balance
            if charge > 0:
                charged = cursor.execute(
                "UPDATE alertsubscriptions SET balance = balance - ? WHERE userId = ? AND balance >= ?",
                (charge, userID, charge))
                if charged.rowcount != 1:
                    conn.rollback()
                    return "INSUFFICIENT_BALANCE", balance
            elif row is None:
                cursor.execute(
                    "INSERT OR IGNORE INTO alertsubscriptions (userId, balance, scannerJobs) VALUES (?, 0, '')",
                    (userID,))
            cursor.execute(self._ADD_JOB_TO_USER, (scanId, scanId, scanId, userID))
            cursor.execute(self._UPSERT_SCANNER_USER, (scanId, str(userID)))
            cursor.execute(
                """
                INSERT OR REPLACE INTO standingsubscriptions
                (userId, scannerId, plan, validUntil, lastChargedOn, price, createdOn, autoRenew,
                 chargedAt, refunded)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (userID, scanId, plan, validUntil,
                 (chargedFor or today) if plan == SubscriptionPlan.CREDITS else today,
                 charge, today, 1 if (autoRenew or plan == SubscriptionPlan.CREDITS) else 0,
                 self._chargeStamp(today)))
            conn.commit()
            self._afterCommit()
            return "SUBSCRIBED", balance - charge
        except Exception as e:  # pragma: no cover
            print(f"Could not subscribeToScan UserID: {userID}\n{e}")
            default_logger().debug(e, exc_info=True)
            try:
                if conn is not None:
                    conn.rollback()
            except Exception:
                pass
            return "ERROR", 0

    def standingSubscriptions(self, userID=None):
        """Standing subscriptions as dicts (for one user, or all users)."""
        subs = []
        try:
            if not self.ensureSubscriptionSchema():
                return subs
            query = ("SELECT userId, scannerId, plan, validUntil, lastChargedOn, price, autoRenew, "
                     "chargedAt, refunded "
                     "FROM standingsubscriptions")
            result = self.execute_query(
                query + (" WHERE userId = ?" if userID is not None else ""),
                (userID,) if userID is not None else None)
            for row in (result.fetchall() if result else []):
                subs.append({"userId": row[0], "scannerId": row[1], "plan": row[2],
                             "validUntil": row[3] or "", "lastChargedOn": row[4] or "",
                             "price": row[5] or 0, "autoRenew": bool(row[6]),
                             "chargedAt": row[7] or "", "refunded": bool(row[8])})
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)
        return subs

    @staticmethod
    def _chargeStamp(day=None):
        """'YYYY-MM-DD HH:MM:SS' for a charge taken on ``day`` now (same format as alertssummary)."""
        day = day or PKDateUtilities.YmdStringFromDate()
        return f"{day} {PKDateUtilities.currentDateTime().strftime('%H:%M:%S')}"

    def _materialiseScan(self, userID, scanId):
        """Add a scan to the "active today" view for a user."""
        self.execute_query(
            "INSERT INTO alertsubscriptions (userId, balance, scannerJobs) VALUES (?, 0, '') "
            "ON CONFLICT(userId) DO NOTHING", (userID,), commit=True)
        self.execute_query(self._ADD_JOB_TO_USER, (scanId, scanId, scanId, userID), commit=True)
        self.execute_query(self._UPSERT_SCANNER_USER, (scanId, str(userID)), commit=True)

    def _chargeCreditsDay(self, userID, scanId, price, day):
        """Take one day's CREDITS charge atomically.
        Returns one of: 'OK', 'ALREADY_DONE', 'INSUFFICIENT_BALANCE', 'ERROR'.
        """
        conn = self.connection()
        try:
            cursor = conn.cursor()
            bal_row = cursor.execute(
                "SELECT balance FROM alertsubscriptions WHERE userId = ?", (userID,)
            ).fetchone()
            if price > 0 and (bal_row is None or (bal_row[0] or 0) < price):
                return "INSUFFICIENT_BALANCE"
            marked = cursor.execute(
                "UPDATE standingsubscriptions SET lastChargedOn = ?, chargedAt = ?, refunded = 0 "
                "WHERE userId = ? AND scannerId = ? AND lastChargedOn != ?",
                (day, self._chargeStamp(day), userID, scanId, day))
            if marked.rowcount != 1:
                conn.rollback()
                chk = cursor.execute(
                    "SELECT lastChargedOn FROM standingsubscriptions WHERE userId = ? AND scannerId = ?",
                    (userID, scanId),
                ).fetchone()
                return "ALREADY_DONE" if (chk and chk[0] == day) else "ERROR"
            if price > 0:
                paid = cursor.execute(
                    "UPDATE alertsubscriptions SET balance = balance - ? WHERE userId = ? AND balance >= ?",
                    (price, userID, price))
                if paid.rowcount != 1:
                    conn.rollback()
                    return "INSUFFICIENT_BALANCE"
            cursor.execute(
                "UPDATE users SET otpvaliduntil = ? WHERE userid = ? AND (otpvaliduntil IS NULL OR otpvaliduntil < ?)",
                (day, userID, day))
            conn.commit()
            self._afterCommit()
            return "OK"
        except Exception as e:
            default_logger().warning(f"_chargeCreditsDay failed for UserID {userID}, {scanId}: {e}")
            default_logger().debug(e, exc_info=True)
            try:
                conn.rollback()
            except Exception:
                pass
            return "ERROR"

    # ---- reversal of charges that bought no alerts --------------------------------------
    def _alertsSince(self, cursor, userID, since):
        """Alerts recorded for a user at or after a 'YYYY-MM-DD HH:MM:SS' moment."""
        return cursor.execute(
            "SELECT COUNT(*) FROM alertssummary WHERE userId = ? AND timestamp >= ?",
            (userID, since)).fetchone()[0]

    def _reverseCharge(self, cursor, userID, scanId, price, deleteRow):
        """
        The ONE place a charge is reversed. The standing row is the guard: it only matches while
        ``refunded = 0``, so whichever of the end-of-day settlement and the user's cancellation
        gets here first reverses the charge, and the other finds nothing to reverse. Must run
        inside the caller's transaction (it does not commit).
        """
        if deleteRow:
            gate = cursor.execute(
                "DELETE FROM standingsubscriptions WHERE userId = ? AND scannerId = ? AND refunded = 0",
                (userID, scanId))
        else:
            gate = cursor.execute(
                "UPDATE standingsubscriptions SET refunded = 1 "
                "WHERE userId = ? AND scannerId = ? AND refunded = 0", (userID, scanId))
        if gate.rowcount != 1:
            return False
        credited = cursor.execute(
            "UPDATE alertsubscriptions SET balance = balance + ? WHERE userId = ?", (price, userID))
        if credited.rowcount != 1:
            raise RuntimeError("no balance row to credit")  # rolls the whole reversal back
        return True

    def _remainingSubscriptions(self, userID, excluding=None):
        """Scan ids a user is still subscribed to (today's view plus standing plans, e.g. dormant credits)."""
        remaining = []
        try:
            for sub in self.standingSubscriptions(userID):
                remaining.append(sub["scannerId"])
            user = self.alertsForUser(userID)
            remaining += [j for j in (user.scannerJobs if user is not None else []) if j]
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)
        return [j for j in dict.fromkeys(remaining) if j != excluding]

    def cancelScanSubscription(self, userID, scanId):
        """Unsubscribe a user from a scan and reverse the charge if it bought nothing.

        The charge is reversed (once) only if the user has received NO alert since it was taken and
        this was the only scan option they were subscribed to. If any alert was sent, or the charge
        was already reversed (for example by the end-of-day settlement), nothing is returned.
        Either way the user is unsubscribed.

        Returns:
            dict: {"removed": bool, "refunded": amount (0 if none), "balance": current balance,
            "remaining": [scan ids still subscribed to]}
        """
        scanId = str(scanId).strip().upper()
        refunded = 0
        conn = None
        try:
            if self.ensureSubscriptionSchema():
                conn = self.connection()
                cursor = conn.cursor()
                row = cursor.execute(
                    "SELECT price, chargedAt FROM standingsubscriptions "
                    "WHERE userId = ? AND scannerId = ? AND refunded = 0", (userID, scanId)).fetchone()
                eligible = (row is not None and (row[0] or 0) > 0 and row[1]
                            and not self._remainingSubscriptions(userID, excluding=scanId)
                            and self._alertsSince(cursor, userID, row[1]) == 0)
                if eligible and self._reverseCharge(cursor, userID, scanId, row[0], deleteRow=True):
                    conn.commit()
                    self._afterCommit()
                    refunded = row[0]
                else:
                    conn.rollback()
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)
            try:
                if conn is not None:
                    conn.rollback()
            except Exception:
                pass
            refunded = 0
        removed = self.removeScannerJob(userID, scanId)
        user = self.alertsForUser(userID)
        return {"removed": bool(removed) or refunded > 0, "refunded": refunded,
                "balance": (user.balance or 0) if user is not None else 0,
                "remaining": self._remainingSubscriptions(userID, excluding=scanId)}

    def refundUnalertedCharges(self, today=None):
        """End-of-day settlement: reverse one-day charges for days on which the user got no alert.

        For every unreversed charge that bought a single trading day (DAILY, CREDITS, ALL_1D) whose
        day is today or earlier: if the user was sent no alert at all on that day, the charge is
        reversed, once. A single alert on that day, for any of the user's subscriptions, keeps
        every charge of theirs for the day. Longer packages are not touched.

        Returns:
            list[dict]: {"userId", "scannerId", "amount", "day", "balance", "remaining"} per reversal
        """
        done = []
        today = today or PKDateUtilities.YmdStringFromDate()
        for sub in self.standingSubscriptions():
            day, price = sub["lastChargedOn"], sub["price"]
            if (sub["refunded"] or not sub["chargedAt"] or price <= 0 or not day or day > today
                    or sub["plan"] not in SubscriptionPlan.ONE_DAY_PLANS):
                continue
            userID, scanId = sub["userId"], sub["scannerId"]
            conn = None
            try:
                conn = self.connection()
                cursor = conn.cursor()
                alerts = cursor.execute(
                    "SELECT COUNT(*) FROM alertssummary WHERE userId = ? AND substr(timestamp, 1, 10) = ?",
                    (userID, day)).fetchone()[0]
                if alerts == 0 and self._reverseCharge(cursor, userID, scanId, price, deleteRow=False):
                    conn.commit()
                    self._afterCommit()
                    user = self.alertsForUser(userID)
                    done.append({"userId": userID, "scannerId": scanId, "amount": price, "day": day,
                                 "balance": (user.balance or 0) if user is not None else 0,
                                 "remaining": self._remainingSubscriptions(userID, excluding=None)})
                else:
                    conn.rollback()
            except Exception as e:  # pragma: no cover
                default_logger().debug(e, exc_info=True)
                try:
                    if conn is not None:
                        conn.rollback()
                except Exception:
                    pass
        return done

    def setAutoRenew(self, userID, scanId, enabled):
        """Turn auto-renew on/off for a standing subscription (CREDITS cannot be turned off: cancel it)."""
        try:
            if not self.ensureSubscriptionSchema():
                return False
            result = self.execute_query(
                "UPDATE standingsubscriptions SET autoRenew = ? WHERE userId = ? AND scannerId = ? AND plan != ?",
                (1 if enabled else 0, userID, str(scanId).strip().upper(), SubscriptionPlan.CREDITS),
                commit=True)
            return bool(result is not None and result.rowcount == 1)
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)
            return False

    def _renewTerm(self, userID, scanId, price, plan, today):
        """Charge the next term of an expired auto-renew plan atomically.
        Returns one of: 'OK', 'ALREADY_DONE', 'INSUFFICIENT_BALANCE', 'ERROR'.
        """
        conn = self.connection()
        try:
            cfg = self.getPlanConfig().get(str(plan).upper(), {})
            days = cfg.get("validityDays") or SubscriptionPlan.VALIDITY_DAYS.get(str(plan).upper(), 1)
            new_until = PKDateUtilities.YmdStringFromDate(
                PKDateUtilities.dateFromYmdString(today), n=max(0, int(days) - 1)
            )
            cursor = conn.cursor()
            bal_row = cursor.execute(
                "SELECT balance FROM alertsubscriptions WHERE userId = ?", (userID,)
            ).fetchone()
            if price > 0 and (bal_row is None or (bal_row[0] or 0) < price):
                return "INSUFFICIENT_BALANCE"
            extended = cursor.execute(
                "UPDATE standingsubscriptions SET validUntil = ?, lastChargedOn = ?, chargedAt = ?, refunded = 0 "
                "WHERE userId = ? AND scannerId = ? AND validUntil != '' AND validUntil < ?",
                (new_until, today, self._chargeStamp(today),
                 userID, scanId, today))
            if extended.rowcount != 1:
                conn.rollback()
                chk = cursor.execute(
                    "SELECT validUntil FROM standingsubscriptions WHERE userId = ? AND scannerId = ?",
                    (userID, scanId),
                ).fetchone()
                return "ALREADY_DONE" if (chk and (chk[0] or "") >= today) else "ERROR"
            if price > 0:
                paid = cursor.execute(
                    "UPDATE alertsubscriptions SET balance = balance - ? WHERE userId = ? AND balance >= ?",
                    (price, userID, price))
                if paid.rowcount != 1:
                    conn.rollback()
                    return "INSUFFICIENT_BALANCE"
            # Keep users.otpvaliduntil / subscriptionmodel in sync so w18 does not expire the renewed user
            from PKDevTools.classes.UserSubscriptions import PKUserSusbscriptions
            model_val = str(PKUserSusbscriptions.ALL_SCANS_MODEL_VALUE.get(str(plan).upper(), ""))
            if model_val:
                cursor.execute(
                    "UPDATE users SET subscriptionmodel = ?, otpvaliduntil = ? WHERE userid = ?",
                    (model_val, new_until, userID))
            else:
                cursor.execute(
                    "UPDATE users SET otpvaliduntil = ? WHERE userid = ? AND (otpvaliduntil IS NULL OR otpvaliduntil < ?)",
                    (new_until, userID, new_until))
            conn.commit()
            self._afterCommit()
            return "OK"
        except Exception as e:
            default_logger().warning(f"_renewTerm failed for UserID {userID}, {scanId}: {e}")
            default_logger().debug(e, exc_info=True)
            try:
                conn.rollback()
            except Exception:
                pass
            return "ERROR"

    HOLIDAYS_FILE_ENV = "PK_NSE_HOLIDAYS_FILE"
    HOLIDAYS_RELATIVE = os.path.join(".github", "dependencies", "nse-holidays.json")

    @staticmethod
    def _localHolidayDates():
        """Capital-market holidays ('YYYY-MM-DD') from the checked-out ``nse-holidays.json``
        (the file PKNSETools keeps up to date), or None if there is no readable copy.

        Looked up in $PK_NSE_HOLIDAYS_FILE, then ``.github/dependencies/`` under the current
        directory, $GITHUB_WORKSPACE and their parents - so workflows and the bot need no network.
        """
        import json
        from datetime import datetime
        candidates = []
        override = os.environ.get(DBManager.HOLIDAYS_FILE_ENV)
        if override:
            candidates.append(override)
        roots = [os.getcwd(), os.environ.get("GITHUB_WORKSPACE") or ""]
        for root in roots:
            root = os.path.abspath(root) if root else ""
            for _ in range(4):
                if not root:
                    break
                candidates.append(os.path.join(root, DBManager.HOLIDAYS_RELATIVE))
                parent = os.path.dirname(root)
                if parent == root:
                    break
                root = parent
        for path in candidates:
            try:
                if not os.path.isfile(path):
                    continue
                with open(path, "r", encoding="utf-8") as f:
                    entries = json.load(f)["CM"]   # CM = Capital Markets
                return {datetime.strptime(str(e["tradingDate"]), "%d-%b-%Y").strftime("%Y-%m-%d")
                        for e in entries}
            except Exception as e:
                default_logger().debug(f"Unreadable holidays file {path}: {e}")
        return None

    @staticmethod
    def _isTradingDay(ymd):
        """True on a weekday that is not an NSE holiday.

        A weekend is certain. Holidays come from the checked-out ``nse-holidays.json`` first; only
        without that file is the network copy tried. If neither can be read the weekday is treated
        as a trading day (charging is then only as early as before, never later than market open).
        """
        try:
            day = PKDateUtilities.dateFromYmdString(ymd)
            if day.weekday() > 4:
                return False
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)
            return True
        local = DBManager._localHolidayDates()
        if local is not None:
            return str(ymd)[:10] not in local
        try:
            holiday, _ = PKDateUtilities.isHoliday(day)
            return not holiday
        except Exception as e:  # pragma: no cover
            default_logger().debug(e, exc_info=True)
            return True

    def restoreStandingSubscriptions(self, today=None, charge=True):
        """Rebuild the "active today" view from the standing subscriptions.

        Idempotent. Term plans (DAILY and the ALL_* packages) are kept while ``validUntil >= today``
        and dropped after. CREDITS subscriptions are kept as long as each trading day's
        charge can be paid from the balance: with ``charge=True`` (market open) one day is
        charged once per day and the scan is restored, or the subscription lapses if the
        balance is short; with ``charge=False`` (the daily reset) they are left dormant.

        Args:
            today (str, optional): YYYY-MM-DD the view is being built for (default today, IST)
            charge (bool): Whether CREDITS subscriptions may be charged and restored now

        ``charge`` is ignored (treated as False) when ``today`` is a weekend or exchange holiday.

        Auto-renew plans (``autoRenew``) whose term ended are not dropped: at market open the next
        term is charged (``renewed``) or, if the balance is short, the plan lapses.

        Returns:
            dict: {"restored": [(userId, scanId)], "expired": [...], "lapsed": [...],
            "renewed": [(userId, scanId, price)], "failed": [(userId, scanId)]}. ``failed`` lists
            subscriptions that hit a transient error and are untouched: call again until it is empty.
        """
        outcome = {"restored": [], "expired": [], "lapsed": [], "renewed": [], "failed": []}
        today = today or PKDateUtilities.YmdStringFromDate()
        # Plans are paid per MARKET day. A weekend or exchange holiday must never charge a credits
        # day or renew a term (it used to drain balances until the plan lapsed); the next trading
        # day does the charging.
        if charge and not self._isTradingDay(today):
            charge = False
        for sub in self.standingSubscriptions():
            userID, scanId = sub["userId"], sub["scannerId"]
            try:
                if sub["plan"] == SubscriptionPlan.CREDITS:
                    if sub["lastChargedOn"] != today:
                        if not charge:
                            continue  # dormant until market open
                        res = self._chargeCreditsDay(userID, scanId, sub["price"], today)
                        if res == "INSUFFICIENT_BALANCE":
                            self.removeScannerJob(userID, scanId)
                            outcome["lapsed"].append((userID, scanId))
                            continue
                        elif res == "ERROR":
                            self._noteRestoreFailure(outcome, userID, scanId, "charging a credits day")
                            continue  # transient DB error: keep standing row; the caller retries
                elif sub["validUntil"] and sub["validUntil"] < today:
                    if sub["autoRenew"]:
                        if not charge:
                            continue  # dormant until market open, when the next term is charged
                        res = self._renewTerm(userID, scanId, sub["price"], sub["plan"], today)
                        if res == "INSUFFICIENT_BALANCE":
                            self.removeScannerJob(userID, scanId)
                            outcome["lapsed"].append((userID, scanId))
                            continue
                        elif res == "ERROR":
                            self._noteRestoreFailure(outcome, userID, scanId, "renewing the next term")
                            continue  # transient DB error: keep standing row; the caller retries
                        if res == "OK":
                            outcome["renewed"].append((userID, scanId, sub["price"]))
                    else:
                        self.removeScannerJob(userID, scanId)
                        outcome["expired"].append((userID, scanId))
                        continue
                self._materialiseScan(userID, scanId)
                outcome["restored"].append((userID, scanId))
            except Exception as e:
                self._noteRestoreFailure(outcome, userID, scanId, f"restoring ({e})")
        return outcome

    @staticmethod
    def _noteRestoreFailure(outcome, userID, scanId, what):
        """A subscription could not be processed right now. Record it so the caller knows the day is
        NOT done (it used to be dropped silently: the user then got no alerts and no notice)."""
        outcome.setdefault("failed", []).append((userID, scanId))
        message = f"Could not finish {what} for {scanId} of UserID {userID}; it will be retried"
        print(message)
        default_logger().warning(message)

    def getPayingUsers(self):
        """Retrieve all users with active subscriptions or positive balance.

        Returns:
            list[PKUser]: List of paying users with subscription info
        """
        users = []
        try:
            query = """
                SELECT DISTINCT u.userId, u.username, u.subscriptionmodel, a.balance
                FROM users u
                LEFT JOIN alertsubscriptions a ON u.userId = a.userId
                WHERE COALESCE(a.balance, 0) > 0 OR (u.subscriptionmodel != '' and u.subscriptionmodel != '0');
            """
            result = self.execute_query(query)
            if result:
                for row in result.fetchall():
                    users.append(PKUser.payingUserFromDBRecord(row))
                if not users:
                    default_logger().debug("Paying Users not found!")
        except Exception as e:  # pragma: no cover
            print(f"Could not getPayingUsers\n{e}")
            default_logger().debug(e, exc_info=True)
        return users

    def addAlertSummary(self, user_id, scanner_id, timestamp=None):
        """Record that an alert was sent to a user.

        Args:
            user_id (int): Recipient user ID
            scanner_id (str): Scanner job ID that triggered alert
            timestamp (str, optional): Time of alert (defaults to now)
        """
        try:
            if timestamp is None:
                timestamp = PKDateUtilities.currentDateTime().strftime(
                    "%Y-%m-%d %H:%M:%S"
                )

            query = """
                INSERT INTO alertssummary (userId, scannerId, timestamp)
                VALUES (?, ?, ?)
            """
            result = self.execute_query(
                query, (user_id, scanner_id, timestamp), commit=True
            )
            if result and result.rowcount > 0:
                default_logger().debug(f"addAlertSummary:User: {user_id} inserted!")
            return result.rowcount == 1
        except Exception as e:  # pragma: no cover
            print(f"Could not addAlertSummary UserID: {user_id}\n{e}")
            default_logger().debug(e, exc_info=True)
            return False

    # ------------------------------------------------------------------
    # Daily Data Encryption Keys (Base T-1 + Paid T Delta)
    # ------------------------------------------------------------------
    _dataKeysSchemaReadyFor = set()

    def ensureDataKeysSchema(self):
        """Create the datakeys table if missing (never alters existing tables)."""
        key = str(self.url or self.sqlitePath or "local")
        if key in DBManager._dataKeysSchemaReadyFor:
            return True
        try:
            self.execute_query(
                """
                CREATE TABLE IF NOT EXISTS datakeys (
                    keyDate TEXT PRIMARY KEY,
                    baseKey TEXT NOT NULL,
                    paidKey TEXT NOT NULL,
                    createdAt TEXT DEFAULT ''
                )
                """,
                commit=True,
            )
            DBManager._dataKeysSchemaReadyFor.add(key)
        except Exception as e:  # pragma: no cover
            default_logger().debug(f"Could not ensureDataKeysSchema: {e}", exc_info=True)
        return key in DBManager._dataKeysSchemaReadyFor

    def saveDataKeys(self, keyDate: str, baseKey: str, paidKey: str) -> bool:
        """Upsert the Base (T-1) and Paid (T delta) DEKs for ``keyDate`` (YYYY-MM-DD)."""
        try:
            if not self.ensureDataKeysSchema():
                return False
            created_at = PKDateUtilities.currentDateTime().isoformat()
            result = self.execute_query(
                """
                INSERT INTO datakeys (keyDate, baseKey, paidKey, createdAt)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(keyDate) DO UPDATE SET
                    baseKey = excluded.baseKey,
                    paidKey = excluded.paidKey,
                    createdAt = excluded.createdAt
                """,
                (str(keyDate), str(baseKey), str(paidKey), created_at),
                commit=True,
            )
            return bool(result is not None)
        except Exception as e:  # pragma: no cover
            default_logger().debug(f"Could not saveDataKeys for {keyDate}: {e}", exc_info=True)
            return False

    def getDataKeys(self, keyDate: str = None):
        """Return ``{'date': ..., 'baseKey': ..., 'paidKey': ...}`` for ``keyDate`` or latest."""
        try:
            if not self.ensureDataKeysSchema():
                return None
            if keyDate:
                result = self.execute_query(
                    "SELECT keyDate, baseKey, paidKey FROM datakeys WHERE keyDate = ?",
                    (str(keyDate),),
                )
            else:
                result = self.execute_query(
                    "SELECT keyDate, baseKey, paidKey FROM datakeys ORDER BY keyDate DESC LIMIT 1"
                )
            row = result.fetchone() if result else None
            if row:
                return {"date": row[0], "baseKey": row[1], "paidKey": row[2]}
        except Exception as e:  # pragma: no cover
            default_logger().debug(f"Could not getDataKeys: {e}", exc_info=True)
        return None

    DATA_KEYRING_DAYS = 90  # how far back a paid plan's key ring reaches (historical intraday analysis)

    def getRecentPaidKeys(self, days: int = None):
        """Return ``{keyDate: paidKey}`` for the last ``days`` CALENDAR days (default 90), counted back
        from the newest stored key - the keyring embedded in a paid user's plan PDF so historical
        intraday files can be opened.  Only days that have a ``datakeys`` row can be included."""
        days = int(days if days is not None else self.DATA_KEYRING_DAYS)
        try:
            if not self.ensureDataKeysSchema():
                return {}
            result = self.execute_query(
                "SELECT keyDate, paidKey FROM datakeys ORDER BY keyDate DESC LIMIT ?", (days + 31,))
            rows = [r for r in (result.fetchall() if result else []) if r and r[1]]
            if not rows:
                return {}
            import datetime as _dt
            latest = _dt.datetime.strptime(str(rows[0][0])[:10], "%Y-%m-%d").date()
            cutoff = (latest - _dt.timedelta(days=days)).strftime("%Y-%m-%d")
            return {str(r[0]): r[1] for r in rows if str(r[0])[:10] > cutoff}
        except Exception as e:  # pragma: no cover
            default_logger().debug(f"Could not getRecentPaidKeys: {e}", exc_info=True)
            return {}

    @contextlib.contextmanager
    def transaction(self):
        """Provides a transactional scope around a series of operations."""
        conn = None
        conn = self.connection()
        try:
            yield conn  # The block of code inside 'with' runs here
            conn.commit()
            self._afterCommit()
        except Exception as e:
            if conn:
                conn.rollback()
            default_logger().error(f"Transaction failed: {e}")
            raise
        finally:
            pass  # Don't close connection - let the pool manage it

    # ------------------------------------------------------------------
    # Dynamic Plan Config (festive discounts / validity overrides) & Owner Grants
    # ------------------------------------------------------------------
    _planConfigSchemaReadyFor = set()

    def ensurePlanConfigSchema(self):
        key = str(self.url or self.sqlitePath or "local")
        if key in DBManager._planConfigSchemaReadyFor:
            return True
        try:
            self.execute_query(
                """
                CREATE TABLE IF NOT EXISTS planconfig (
                    plan TEXT PRIMARY KEY,
                    price REAL,
                    validityDays INTEGER,
                    updatedAt TEXT DEFAULT ''
                )
                """,
                commit=True,
            )
            DBManager._planConfigSchemaReadyFor.add(key)
        except Exception as e:  # pragma: no cover
            default_logger().debug(f"Could not ensurePlanConfigSchema: {e}", exc_info=True)
        return key in DBManager._planConfigSchemaReadyFor

    def setPlanConfig(self, plan: str, price=None, validityDays=None) -> bool:
        """Override price and/or validityDays for a plan (DAILY, PIPED, CREDITS, ALL_1D..ALL_1Y)."""
        try:
            if not self.ensurePlanConfigSchema():
                return False
            plan_key = str(plan).strip().upper()
            now_iso = PKDateUtilities.currentDateTime().isoformat()
            self.execute_query(
                """
                INSERT INTO planconfig (plan, price, validityDays, updatedAt)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(plan) DO UPDATE SET
                    price = COALESCE(excluded.price, planconfig.price),
                    validityDays = COALESCE(excluded.validityDays, planconfig.validityDays),
                    updatedAt = excluded.updatedAt
                """,
                (plan_key, float(price) if price is not None else None,
                 int(validityDays) if validityDays is not None else None, now_iso),
                commit=True,
            )
            return True
        except Exception as e:  # pragma: no cover
            default_logger().debug(f"Could not setPlanConfig: {e}", exc_info=True)
            return False

    def resetPlanConfig(self, plan: str = None) -> bool:
        """Clear one or all plan price/validity overrides back to defaults."""
        try:
            if not self.ensurePlanConfigSchema():
                return False
            if plan:
                self.execute_query("DELETE FROM planconfig WHERE plan = ?", (str(plan).strip().upper(),), commit=True)
            else:
                self.execute_query("DELETE FROM planconfig", commit=True)
            return True
        except Exception as e:  # pragma: no cover
            default_logger().debug(f"Could not resetPlanConfig: {e}", exc_info=True)
            return False

    def getPlanConfig(self) -> dict:
        """Return ``{PLAN: {'price': float|None, 'validityDays': int|None}}``."""
        out = {}
        try:
            if not self.ensurePlanConfigSchema():
                return out
            res = self.execute_query("SELECT plan, price, validityDays FROM planconfig")
            for row in (res.fetchall() if res else []):
                out[str(row[0]).upper()] = {"price": row[1], "validityDays": row[2]}
        except Exception as e:  # pragma: no cover
            default_logger().debug(f"Could not getPlanConfig: {e}", exc_info=True)
        return out

    def extendStandingPlan(self, extraDays: int, plan: str = None, userID: int = None) -> list:
        """Extend validUntil by ``extraDays`` for all active subscribers of ``plan`` and/or ``userID``.

        Returns list of affected userIDs.
        """
        affected = []
        today = PKDateUtilities.YmdStringFromDate()
        try:
            if not self.ensureSubscriptionSchema():
                return affected
            subs = self.standingSubscriptions(userID=userID)
            for sub in subs:
                if plan and str(sub["plan"]).upper() != str(plan).upper():
                    continue
                cur_until = sub.get("validUntil") or today
                base_date = max(cur_until, today)
                new_until = PKDateUtilities.YmdStringFromDate(
                    PKDateUtilities.dateFromYmdString(base_date), n=int(extraDays)
                )
                self.execute_query(
                    "UPDATE standingsubscriptions SET validUntil = ? WHERE userId = ? AND scannerId = ?",
                    (new_until, sub["userId"], sub["scannerId"]), commit=True,
                )
                self.execute_query(
                    "UPDATE users SET otpvaliduntil = ? WHERE userid = ?",
                    (new_until, sub["userId"]), commit=True,
                )
                affected.append(sub["userId"])
            # Also handle users who hold a direct users.otpvaliduntil without a standingsubscriptions row
            if userID is not None and int(userID) not in affected:
                rows = self.getUserByID(int(userID))
                if rows:
                    cur_until = (rows[0].otpvaliduntil or "").strip() or today
                    base_date = max(cur_until, today)
                    new_until = PKDateUtilities.YmdStringFromDate(
                        PKDateUtilities.dateFromYmdString(base_date), n=int(extraDays)
                    )
                    self.execute_query(
                        "UPDATE users SET otpvaliduntil = ? WHERE userid = ?",
                        (new_until, int(userID)), commit=True,
                    )
                    affected.append(int(userID))
        except Exception as e:  # pragma: no cover
            default_logger().debug(f"Could not extendStandingPlan: {e}", exc_info=True)
        return list(dict.fromkeys(affected))

    def grantComplimentaryPlan(self, userID: int, plan: str, validityDays: int = None, today: str = None) -> tuple:
        """Owner giveaway: grant a premium plan with ₹ 0 charge. Returns ``(ok, validUntil)``."""
        plan = str(plan).strip().upper()
        today = today or PKDateUtilities.YmdStringFromDate()
        if plan not in SubscriptionPlan.ALL:
            return False, ""
        try:
            if not self.ensureSubscriptionSchema():
                return False, ""
            cfg = self.getPlanConfig().get(plan, {})
            days = int(validityDays or cfg.get("validityDays") or SubscriptionPlan.VALIDITY_DAYS.get(plan, 1))
            valid_until = PKDateUtilities.YmdStringFromDate(
                PKDateUtilities.dateFromYmdString(today), n=max(0, days - 1)
            )
            from PKDevTools.classes.UserSubscriptions import PKUserSusbscriptions
            model_val = str(PKUserSusbscriptions.ALL_SCANS_MODEL_VALUE.get(plan, 130))
            scan_id = SubscriptionPlan.ALL_SCANS if SubscriptionPlan.isAllScansPlan(plan) else SubscriptionPlan.ALL_SCANS
            self._materialiseScan(int(userID), scan_id)
            self.execute_query(
                """
                INSERT OR REPLACE INTO standingsubscriptions
                (userId, scannerId, plan, validUntil, lastChargedOn, price, createdOn, autoRenew, chargedAt, refunded)
                VALUES (?, ?, ?, ?, ?, 0, ?, 0, ?, 0)
                """,
                (int(userID), scan_id, plan, valid_until, today, today, self._chargeStamp(today)),
                commit=True,
            )
            self.execute_query(
                "UPDATE users SET subscriptionmodel = ?, otpvaliduntil = ? WHERE userid = ?",
                (model_val, valid_until, int(userID)),
                commit=True,
            )
            return True, valid_until
        except Exception as e:  # pragma: no cover
            default_logger().debug(f"Could not grantComplimentaryPlan: {e}", exc_info=True)
            return False, ""


if __name__ == "__main__":  # python -m PKDevTools.classes.DBManager  -> final "publish" step of a bot workflow
    import sys
    sys.exit(DBManager.publishAtExit())
