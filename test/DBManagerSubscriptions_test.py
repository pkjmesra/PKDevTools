"""Standing alert subscriptions (weekly / monthly / credits) and the daily reset.

The real DBManager SQL runs on an in-memory SQLite database with the remote schema, so
atomicity, charging and what survives the reset are tested for real, with no network.
"""
import sqlite3

import pytest

from PKDevTools.classes.DBManager import DBManager, SubscriptionPlan
from PKDevTools.classes.PKDateUtilities import PKDateUtilities

SCHEMA = """
CREATE TABLE alertsubscriptions(userId INTEGER PRIMARY KEY, balance REAL DEFAULT 0, scannerJobs TEXT DEFAULT '');
CREATE TABLE scannerjobs(scannerId TEXT PRIMARY KEY, users TEXT DEFAULT '');
CREATE TABLE alertssummary(userId INTEGER, scannerId TEXT, timestamp TEXT);
"""


class SqliteDBManager(DBManager):
    def __init__(self, conn):
        self.libsql_available = False
        self.url = self.token = None
        self.conn = conn

    def connection(self):
        return self.conn


@pytest.fixture
def conn():
    DBManager._schemaReadyFor.clear()
    c = sqlite3.connect(":memory:")
    c.executescript(SCHEMA)
    yield c
    DBManager._schemaReadyFor.clear()


@pytest.fixture
def db(conn):
    return SqliteDBManager(conn)


def ymd(n=0):
    return PKDateUtilities.YmdStringFromDate(n=n)


def fund(db, userId, balance):
    db.execute_query("INSERT INTO alertsubscriptions(userId, balance, scannerJobs) VALUES (?,?,'')",
                     (userId, balance), commit=True)


def balance(db, userId):
    return db.alertsForUser(userId).balance


def active_view(db):
    return {job.scannerId: sorted(u for u in job.userIds if u) for job in db.scannerJobsWithActiveUsers()}


# ---------- plans ----------

def test_plan_validity():
    assert SubscriptionPlan.validUntil("DAILY", "2027-01-10") == "2027-01-10"
    assert SubscriptionPlan.validUntil("WEEKLY", "2027-01-10") == "2027-01-16"
    assert SubscriptionPlan.validUntil("monthly", "2027-01-10") == "2027-02-08"  # 30 days incl. today
    assert SubscriptionPlan.validUntil("CREDITS", "2027-01-10") == ""


# ---------- subscribing ----------

@pytest.mark.parametrize("plan", SubscriptionPlan.ALL)
def test_subscribe_charges_registers_and_remembers_the_plan(db, plan):
    fund(db, 1, 500)
    assert db.subscribeToScan(1, "x_12_23", 100, plan) == ("SUBSCRIBED", 400)
    assert balance(db, 1) == 400
    assert db.alertsForUser(1).scannerJobs == ["X_12_23"]
    assert db.usersForScannerJobId("X_12_23") == ["1"]
    (sub,) = db.standingSubscriptions(1)
    assert (sub["scannerId"], sub["plan"], sub["price"]) == ("X_12_23", plan, 100)
    assert sub["validUntil"] == SubscriptionPlan.validUntil(plan, ymd())


@pytest.mark.parametrize("have", [0, 99.5])
def test_insufficient_balance_changes_nothing(db, have):
    fund(db, 1, have)
    assert db.subscribeToScan(1, "X_12_23", 100, "MONTHLY")[0] == "INSUFFICIENT_BALANCE"
    assert balance(db, 1) == have
    assert db.usersForScannerJobId("X_12_23") == []
    assert db.standingSubscriptions() == []


def test_unknown_user_cannot_subscribe(db):
    assert db.subscribeToScan(9, "X_12_23", 10)[0] == "INSUFFICIENT_BALANCE"


def test_invalid_plan_or_scan_is_rejected_without_charge(db):
    fund(db, 1, 100)
    assert db.subscribeToScan(1, "X_12_23", 10, "FOREVER")[0] == "ERROR"
    assert db.subscribeToScan(1, "  ", 10)[0] == "ERROR"
    assert balance(db, 1) == 100


def test_second_subscription_to_same_scan_is_not_charged_again(db):
    fund(db, 1, 500)
    db.subscribeToScan(1, "X_12_23", 100, "WEEKLY")
    assert db.subscribeToScan(1, "X_12_23", 100, "MONTHLY") == ("ALREADY_SUBSCRIBED", 400)
    assert balance(db, 1) == 400
    assert db.standingSubscriptions(1)[0]["plan"] == "WEEKLY"


def test_failure_halfway_rolls_the_charge_back(db, conn):
    fund(db, 1, 500)
    db.ensureSubscriptionSchema()
    conn.execute("DROP TABLE scannerjobs")  # the registration step will fail after the charge ran
    assert db.subscribeToScan(1, "X_12_23", 100, "DAILY")[0] == "ERROR"
    assert balance(db, 1) == 500
    assert db.standingSubscriptions(1) == []
    assert db.alertsForUser(1).scannerJobs == [""]


def test_users_share_a_scan_without_duplicates(db):
    for uid in (1, 2):
        fund(db, uid, 500)
        db.subscribeToScan(uid, "X_12_23", 10, "DAILY")
    assert sorted(db.usersForScannerJobId("X_12_23")) == ["1", "2"]


# ---------- the daily reset ----------

def test_reset_drops_daily_but_keeps_weekly_and_monthly(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "X_DAILY", 10, "DAILY")
    db.subscribeToScan(1, "X_WEEKLY", 10, "WEEKLY")
    db.subscribeToScan(1, "X_MONTHLY", 10, "MONTHLY")
    assert db.resetScannerJobs() is True
    assert active_view(db) == {"X_WEEKLY": ["1"], "X_MONTHLY": ["1"]}
    assert sorted(db.alertsForUser(1).scannerJobs) == ["", "X_MONTHLY", "X_WEEKLY"] or \
        sorted(db.alertsForUser(1).scannerJobs) == ["X_MONTHLY", "X_WEEKLY"]
    assert {s["scannerId"] for s in db.standingSubscriptions(1)} == {"X_WEEKLY", "X_MONTHLY"}
    assert balance(db, 1) == 970  # the reset never charges


def test_reset_is_repeatable(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "X_MONTHLY", 10, "MONTHLY")
    db.resetScannerJobs()
    db.resetScannerJobs()
    assert active_view(db) == {"X_MONTHLY": ["1"]}
    assert db.alertsForUser(1).scannerJobs.count("X_MONTHLY") == 1


def test_monthly_plan_lasts_exactly_thirty_days(db):
    fund(db, 1, 1000)
    start = ymd()
    db.subscribeToScan(1, "X_MONTHLY", 10, "MONTHLY", today=start)
    last_day = ymd(29)
    db.resetScannerJobs()  # clear the view; then simulate the open on the last valid day
    assert db.restoreStandingSubscriptions(today=last_day)["restored"] == [(1, "X_MONTHLY")]
    out = db.restoreStandingSubscriptions(today=ymd(30))
    assert out["expired"] == [(1, "X_MONTHLY")]
    assert db.standingSubscriptions(1) == []
    assert db.usersForScannerJobId("X_MONTHLY") == []


def test_weekly_plan_expires_after_seven_days(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "X_WEEKLY", 10, "WEEKLY", today=ymd())
    assert db.restoreStandingSubscriptions(today=ymd(6))["restored"] == [(1, "X_WEEKLY")]
    assert db.restoreStandingSubscriptions(today=ymd(7))["expired"] == [(1, "X_WEEKLY")]


def test_cancelled_scan_is_not_restored_by_the_reset(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "X_MONTHLY", 10, "MONTHLY")
    assert db.removeScannerJob(1, "X_MONTHLY") is True
    db.resetScannerJobs()
    assert active_view(db) == {}
    assert db.standingSubscriptions(1) == []


def test_cancel_of_one_scan_keeps_the_others(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "X_A", 10, "MONTHLY")
    db.subscribeToScan(1, "X_B", 10, "MONTHLY")
    db.removeScannerJob(1, "X_A")
    db.resetScannerJobs()
    assert active_view(db) == {"X_B": ["1"]}


# ---------- credits: subscribed for as long as the balance lasts ----------

def test_credits_survive_the_reset_dormant_and_are_charged_once_per_day_at_open(db):
    fund(db, 1, 100)
    db.subscribeToScan(1, "X_CR", 31, "CREDITS")        # first day paid now
    assert balance(db, 1) == 69
    db.resetScannerJobs()
    assert active_view(db) == {}                         # dormant, not charged by the reset
    assert balance(db, 1) == 69
    tomorrow = ymd(1)
    out = db.restoreStandingSubscriptions(today=tomorrow)
    assert out["restored"] == [(1, "X_CR")] and out["lapsed"] == []
    assert balance(db, 1) == 38
    db.restoreStandingSubscriptions(today=tomorrow)      # bot restarted the same morning
    assert balance(db, 1) == 38
    assert active_view(db) == {"X_CR": ["1"]}


def test_credits_lapse_when_the_balance_runs_out_and_are_removed(db):
    fund(db, 1, 62)
    db.subscribeToScan(1, "X_CR", 31, "CREDITS")         # 31 left: exactly one more day
    db.resetScannerJobs()
    assert db.restoreStandingSubscriptions(today=ymd(1))["restored"] == [(1, "X_CR")]
    assert balance(db, 1) == 0
    db.resetScannerJobs()
    out = db.restoreStandingSubscriptions(today=ymd(2))
    assert out["lapsed"] == [(1, "X_CR")] and out["restored"] == []
    assert balance(db, 1) == 0                           # never goes negative
    assert db.standingSubscriptions(1) == []
    assert db.usersForScannerJobId("X_CR") == []


def test_topping_up_extends_credits(db):
    fund(db, 1, 31)
    db.subscribeToScan(1, "X_CR", 31, "CREDITS")
    db.resetScannerJobs()
    db.topUpAlertSubscriptionBalance(1, 31)
    assert db.restoreStandingSubscriptions(today=ymd(1))["restored"] == [(1, "X_CR")]


def test_one_users_lapse_does_not_affect_another(db):
    fund(db, 1, 31)
    fund(db, 2, 500)
    db.subscribeToScan(1, "X_CR", 31, "CREDITS")
    db.subscribeToScan(2, "X_CR", 31, "CREDITS")
    db.resetScannerJobs()
    out = db.restoreStandingSubscriptions(today=ymd(1))
    assert out["lapsed"] == [(1, "X_CR")] and out["restored"] == [(2, "X_CR")]
    assert db.usersForScannerJobId("X_CR") == ["2"]


def test_credits_first_charge_can_pay_for_a_later_trading_day(db):
    fund(db, 1, 100)
    next_day = ymd(3)
    db.subscribeToScan(1, "X_CR", 31, "CREDITS", chargedFor=next_day)
    db.resetScannerJobs()
    assert db.restoreStandingSubscriptions(today=next_day)["restored"] == [(1, "X_CR")]
    assert balance(db, 1) == 69  # not charged a second time for that day


def test_restore_never_creates_a_subscription_for_a_user_without_standing_rows(db):
    fund(db, 1, 100)
    assert db.restoreStandingSubscriptions() == {"restored": [], "expired": [], "lapsed": []}
    assert active_view(db) == {}
