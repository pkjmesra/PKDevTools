from datetime import datetime, timedelta
from unittest.mock import MagicMock, call, patch

import libsql
import pytest

from PKDevTools.classes.DBManager import DBManager, PKScannerJob, PKUser, PKUserModel
from PKDevTools.classes.PKDateUtilities import PKDateUtilities


def assert_executed_once(cursor, query, params=None):
    """The one execute() call matched the SQL (whitespace-insensitive) and parameters."""
    assert cursor.execute.call_count == 1, cursor.execute.call_args_list
    args = cursor.execute.call_args.args
    assert " ".join(args[0].split()) == " ".join(query.split())
    if params is not None:
        assert tuple(args[1]) == tuple(params)


@pytest.fixture
def db_manager():
    """Fixture that provides a DBManager instance with mocked connection."""
    with patch("libsql.connect") as mock_connect:
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_conn.cursor.return_value = mock_cursor
        mock_connect.return_value = mock_conn

        manager = DBManager()
        manager.url = "test.db"
        manager.token = "test_token"
        manager.conn = mock_conn
        manager.libsql_available = True  # these tests exercise the Turso (libsql) path

        # Common mock setup
        mock_cursor.execute.return_value = mock_cursor
        mock_cursor.fetchall.return_value = []

        yield manager, mock_conn, mock_cursor


@pytest.fixture
def sample_user():
    """Fixture that provides a sample PKUser instance."""
    user = PKUser()
    user.userid = 123
    user.username = "testuser"
    user.name = "Test User"
    user.email = "test@example.com"
    user.mobile = "1234567890"
    user.totptoken = "TESTTOKEN123"
    user.subscriptionmodel = "premium"
    return user


@pytest.fixture
def sample_scanner_job():
    """Fixture that provides a sample PKScannerJob instance."""
    job = PKScannerJob()
    job.scannerId = "SCAN1"
    job.userIds = ["123", "456"]
    return job


class TestDBManager:
    def test_connection(self, db_manager):
        """Test establishing a database connection."""
        manager, mock_conn, _ = db_manager
        manager.conn = None  # not connected yet
        conn = manager.connection()
        assert conn == mock_conn
        assert manager.connection() is conn  # reused, not reconnected
        libsql.connect.assert_called_once_with(
            database="test.db", auth_token="test_token"
        )

    def test_validate_otp_valid(self, db_manager, sample_user):
        """Test OTP validation with valid OTP."""
        manager, _, mock_cursor = db_manager
        mock_cursor.fetchall.return_value = [
            (
                123,
                "testuser",
                "Test User",
                "test@example.com",
                "1234567890",
                None,
                "TESTTOKEN123",
                "premium",
                "123456",
            )
        ]

        # Mock pyotp verification
        with patch("pyotp.TOTP.verify", return_value=True):
            result = manager.validateOTP(123, "123456")
            assert result is True

    def test_get_user_by_id(self, db_manager, sample_user):
        """Test retrieving user by ID."""
        manager, _, mock_cursor = db_manager
        mock_cursor.fetchall.return_value = [
            (
                123,
                "testuser",
                "Test User",
                "test@example.com",
                "1234567890",
                None,
                "TESTTOKEN123",
                "premium",
                None,
            )
        ]

        users = manager.getUserByID(123)
        assert len(users) == 1
        assert users[0].userid == 123
        mock_cursor.execute.assert_called_once_with(
            "SELECT * FROM users WHERE userid = ?", (123,)
        )

    def test_insert_user(self, db_manager, sample_user):
        """Test inserting a new user."""
        manager, mock_conn, mock_cursor = db_manager
        mock_cursor.rowcount = 1

        manager.insertUser(sample_user)

        expected_query = """
            INSERT INTO users(userid, username, name, email, mobile,
            otpvaliduntil, totptoken, subscriptionmodel)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """
        assert_executed_once(
            mock_cursor, expected_query,
            (
                123,
                "testuser",
                "Test User",
                "test@example.com",
                "1234567890",
                "",  # a missing otpvaliduntil is stored as an empty string
                "TESTTOKEN123",
                "premium",
            ),
        )
        mock_conn.commit.assert_called_once()

    def test_update_user(self, db_manager, sample_user):
        """Test updating user information."""
        manager, mock_conn, mock_cursor = db_manager
        mock_cursor.rowcount = 1

        manager.updateUser(sample_user)

        expected_query = """
            UPDATE users
            SET username = ?, name = ?, email = ?, mobile = ?,
                otpvaliduntil = ?, totptoken = ?, subscriptionmodel = ?, lastotp = ?
            WHERE userid = ?
        """
        assert_executed_once(
            mock_cursor, expected_query,
            (
                "testuser",
                "Test User",
                "test@example.com",
                "1234567890",
                "",
                "TESTTOKEN123",
                "premium",
                "",
                123,
            ),
        )
        mock_conn.commit.assert_called_once()

    def test_get_scanner_jobs_with_active_users(
        self, db_manager, sample_scanner_job):
        """Test retrieving scanner jobs with active users."""
        manager, _, mock_cursor = db_manager
        mock_cursor.fetchall.return_value = [("SCAN1", "123;456")]

        jobs = manager.scannerJobsWithActiveUsers()
        assert len(jobs) == 1
        assert jobs[0].scannerId == "SCAN1"
        assert jobs[0].userIds == ["123", "456"]
        mock_cursor.execute.assert_called_once_with(
            "SELECT * FROM scannerjobs where users != ''"
        )

    def test_top_up_alert_subscription_balance(self, db_manager):
        """Test adding funds to user's alert subscription balance."""
        manager, mock_conn, mock_cursor = db_manager
        mock_cursor.rowcount = 1

        result = manager.topUpAlertSubscriptionBalance(123, 50.0)
        assert result is True

        expected_query = """
            INSERT INTO alertsubscriptions (userId, balance)
            VALUES (?, ?)
            ON CONFLICT(userId) DO UPDATE
            SET balance = balance + excluded.balance;
        """
        assert_executed_once(mock_cursor, expected_query, (123, 50.0))
        mock_conn.commit.assert_called_once()

    def test_reset_scanner_jobs(self, db_manager):
        """Test resetting all scanner jobs."""
        manager, mock_conn, mock_cursor = db_manager
        mock_cursor.rowcount = 1

        # Restoring multi-day subscriptions after the reset is covered in
        # DBManagerSubscriptions_test.py on a real SQLite database.
        with patch.object(manager, "restoreStandingSubscriptions") as restore, \
                patch.object(manager, "refundUnalertedCharges") as settle, \
                patch.object(manager, "purgeOldAlertLog") as purge:
            result = manager.resetScannerJobs()
        purge.assert_called_once()  # alert log older than 3 months is dropped by the daily reset
        settle.assert_called_once()  # no-alert charges are settled before the day's plans are dropped
        restore.assert_called_once()
        assert result is True

        # Check delete call
        calls = [
            call("DELETE from scannerjobs"),
            call("UPDATE alertsubscriptions SET scannerJobs = ''"),
        ]
        mock_cursor.execute.assert_has_calls(calls, any_order=False)
        assert mock_conn.commit.call_count == 2

    def test_add_alert_summary(self, db_manager):
        """Test recording an alert summary."""
        manager, mock_conn, mock_cursor = db_manager
        mock_cursor.rowcount = 1

        test_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with patch(
            "PKDevTools.classes.PKDateUtilities.PKDateUtilities.currentDateTime"
        ) as mock_dt:
            mock_dt.return_value.strftime.return_value = test_time

            manager.addAlertSummary(123, "SCAN1")

            expected_query = """
                INSERT INTO alertssummary (userId, scannerId, timestamp)
                VALUES (?, ?, ?)
            """
            assert_executed_once(mock_cursor, expected_query, (123, "SCAN1", test_time))
            mock_conn.commit.assert_called_once()

    def test_remove_scanner_job(self, db_manager):
        """Test removing a scanner job subscription."""
        manager, mock_conn, mock_cursor = db_manager
        mock_cursor.rowcount = 1

        result = manager.removeScannerJob(123, "SCAN1")
        assert result is True

        # Check the sequence of queries executed
        expected_calls = [
            call(
                """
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
            """.strip(),
                ("SCAN1", "SCAN1", 123),
            ),
            call(
                """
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
            """.strip(),
                ("123", "123", "SCAN1"),
            ),
            call(
                """
                DELETE FROM scannerJobs WHERE scannerId = ? AND (users IS NULL OR users = '');
            """.strip(),
                ("SCAN1",),
            ),
        ]

        # Compare whitespace-insensitively and as an ordered subsequence: the manager may also
        # run housekeeping statements (plan table, standing plan delete) around these three.
        def norm(c):
            return (" ".join(c.args[0].split()),) + tuple(c.args[1:])
        executed = iter(norm(c) for c in mock_cursor.execute.call_args_list)
        for expected in expected_calls:
            assert norm(expected) in executed, f"missing or out of order: {expected}"
        assert mock_conn.commit.call_count >= 3
