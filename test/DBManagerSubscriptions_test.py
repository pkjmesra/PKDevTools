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
    assert SubscriptionPlan.validUntil("ALL_1D", "2027-01-10") == "2027-01-10"
    assert SubscriptionPlan.validUntil("ALL_1W", "2027-01-10") == "2027-01-16"
    assert SubscriptionPlan.validUntil("all_1m", "2027-01-10") == "2027-02-08"  # 30 days incl. today
    assert SubscriptionPlan.validUntil("ALL_6M", "2027-01-10") == "2027-07-10"  # 182 days
    assert SubscriptionPlan.validUntil("ALL_1Y", "2027-01-10") == "2028-01-09"  # 365 days
    assert SubscriptionPlan.validUntil("CREDITS", "2027-01-10") == ""


# ---------- subscribing ----------

@pytest.mark.parametrize("plan", SubscriptionPlan.ALL)
def test_subscribe_charges_registers_and_remembers_the_plan(db, plan):
    fund(db, 1, 500)
    scan = SubscriptionPlan.ALL_SCANS if SubscriptionPlan.isAllScansPlan(plan) else "X_12_23"
    assert db.subscribeToScan(1, "x_12_23", 100, plan) == ("SUBSCRIBED", 400)
    assert balance(db, 1) == 400
    assert db.alertsForUser(1).scannerJobs == [scan]  # all-scans plans are stored under "ALL"
    assert db.usersForScannerJobId(scan) == ["1"]
    (sub,) = db.standingSubscriptions(1)
    assert (sub["scannerId"], sub["plan"], sub["price"]) == (scan, plan, 100)
    assert sub["validUntil"] == SubscriptionPlan.validUntil(plan, ymd())


@pytest.mark.parametrize("have", [0, 99.5])
def test_insufficient_balance_changes_nothing(db, have):
    fund(db, 1, have)
    assert db.subscribeToScan(1, "X_12_23", 100, "ALL_1M")[0] == "INSUFFICIENT_BALANCE"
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
    db.subscribeToScan(1, "X_12_23", 100, "DAILY")
    assert db.subscribeToScan(1, "X_12_23", 100, "CREDITS") == ("ALREADY_SUBSCRIBED", 400)
    assert balance(db, 1) == 400
    assert db.standingSubscriptions(1)[0]["plan"] == "DAILY"


def test_all_scans_plan_is_not_bought_twice_and_blocks_single_scan_charges(db):
    fund(db, 1, 5000)
    assert db.subscribeToScan(1, "ignored", 600, "ALL_1W") == ("SUBSCRIBED", 4400)
    assert db.subscribeToScan(1, "ignored", 2000, "ALL_1M") == ("ALREADY_SUBSCRIBED", 4400)
    # a single scan is already covered: no second charge
    assert db.subscribeToScan(1, "X_12_23", 31, "DAILY") == ("ALREADY_SUBSCRIBED", 4400)
    assert balance(db, 1) == 4400


def test_expired_all_scans_plan_does_not_block_a_single_scan(db):
    fund(db, 1, 5000)
    db.subscribeToScan(1, "x", 600, "ALL_1W", today=ymd(-30))
    assert db.subscribeToScan(1, "X_12_23", 31, "DAILY") == ("SUBSCRIBED", 4369)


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

def test_reset_drops_daily_and_one_day_packages_but_keeps_longer_packages(db):
    fund(db, 1, 1000)
    fund(db, 2, 1000)
    fund(db, 3, 1000)
    db.subscribeToScan(1, "X_DAILY", 10, "DAILY")
    db.subscribeToScan(2, "x", 10, "ALL_1D")
    db.subscribeToScan(3, "x", 10, "ALL_1W")
    assert db.resetScannerJobs() is True
    assert active_view(db) == {"ALL": ["3"]}
    assert [s["plan"] for s in db.standingSubscriptions()] == ["ALL_1W"]
    assert balance(db, 3) == 990  # the reset never charges


def test_reset_is_repeatable(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "x", 10, "ALL_1M")
    db.resetScannerJobs()
    db.resetScannerJobs()
    assert active_view(db) == {"ALL": ["1"]}
    assert db.alertsForUser(1).scannerJobs.count("ALL") == 1


def test_monthly_plan_lasts_exactly_thirty_days(db):
    fund(db, 1, 1000)
    start = ymd()
    db.subscribeToScan(1, "x", 10, "ALL_1M", today=start)
    last_day = ymd(29)
    db.resetScannerJobs()  # clear the view; then simulate the open on the last valid day
    assert db.restoreStandingSubscriptions(today=last_day)["restored"] == [(1, "ALL")]
    out = db.restoreStandingSubscriptions(today=ymd(30))
    assert out["expired"] == [(1, "ALL")]
    assert db.standingSubscriptions(1) == []
    assert db.usersForScannerJobId("ALL") == []


def test_weekly_plan_expires_after_seven_days(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "x", 10, "ALL_1W", today=ymd())
    assert db.restoreStandingSubscriptions(today=ymd(6))["restored"] == [(1, "ALL")]
    assert db.restoreStandingSubscriptions(today=ymd(7))["expired"] == [(1, "ALL")]


def test_long_packages_last_their_full_term(db):
    fund(db, 1, 99999)
    db.subscribeToScan(1, "x", 1, "ALL_1Y", today=ymd())
    assert db.restoreStandingSubscriptions(today=ymd(364))["restored"] == [(1, "ALL")]
    assert db.restoreStandingSubscriptions(today=ymd(365))["expired"] == [(1, "ALL")]


def test_cancelled_scan_is_not_restored_by_the_reset(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "x", 10, "ALL_1M")
    assert db.removeScannerJob(1, "ALL") is True
    db.resetScannerJobs()
    assert active_view(db) == {}
    assert db.standingSubscriptions(1) == []


def test_cancel_for_one_user_keeps_the_others(db):
    fund(db, 1, 1000)
    fund(db, 2, 1000)
    db.subscribeToScan(1, "x", 10, "ALL_1M")
    db.subscribeToScan(2, "x", 10, "ALL_1M")
    db.removeScannerJob(1, "ALL")
    db.resetScannerJobs()
    assert active_view(db) == {"ALL": ["2"]}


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
    assert db.restoreStandingSubscriptions() == {"restored": [], "expired": [], "lapsed": [], "renewed": []}
    assert active_view(db) == {}


# ---------- auto-renew combined with any plan ----------

@pytest.mark.parametrize("plan,days", [("DAILY", 1), ("ALL_1D", 1), ("ALL_1W", 7), ("ALL_1M", 30), ("ALL_6M", 182), ("ALL_1Y", 365)])
def test_auto_renew_charges_the_next_term_when_the_current_one_ends(db, plan, days):
    fund(db, 1, 1000)
    start = ymd()
    db.subscribeToScan(1, "X_A", 100, plan, today=start, autoRenew=True)
    assert balance(db, 1) == 900 and db.standingSubscriptions(1)[0]["autoRenew"] is True
    db.resetScannerJobs()
    last = ymd(days - 1)
    out = db.restoreStandingSubscriptions(today=last)  # still inside the first term: no charge
    assert out["renewed"] == [] and balance(db, 1) == 900
    first_day_after = ymd(days)
    out = db.restoreStandingSubscriptions(today=first_day_after)
    assert out["renewed"] == [(1, "ALL" if plan.startswith("ALL") else "X_A", 100)] and out["expired"] == []
    assert balance(db, 1) == 800
    assert db.standingSubscriptions(1)[0]["validUntil"] == SubscriptionPlan.validUntil(plan, first_day_after)
    db.restoreStandingSubscriptions(today=first_day_after)  # same morning again (restart): no double charge
    assert balance(db, 1) == 800


def test_auto_renew_is_dormant_over_the_reset_and_charged_at_open(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "x", 100, "ALL_1D", today=ymd(-1), autoRenew=True)
    db.resetScannerJobs()  # runs for "tomorrow" without charging
    assert balance(db, 1) == 900 and active_view(db) == {}
    out = db.restoreStandingSubscriptions(today=ymd())
    assert out["renewed"] == [(1, "ALL", 100)] and active_view(db) == {"ALL": ["1"]}


def test_auto_renew_lapses_when_balance_is_short_and_without_it_the_plan_just_expires(db):
    fund(db, 1, 120)
    fund(db, 2, 120)
    db.subscribeToScan(1, "x", 100, "ALL_1D", today=ymd(-3), autoRenew=True)   # 20 left: cannot renew
    db.subscribeToScan(2, "x", 100, "ALL_1D", today=ymd(-3))                   # no auto-renew
    out = db.restoreStandingSubscriptions(today=ymd())
    assert out["lapsed"] == [(1, "ALL")] and out["expired"] == [(2, "ALL")] and out["renewed"] == []
    assert balance(db, 1) == 20 and balance(db, 2) == 20  # nothing was taken
    assert db.standingSubscriptions() == [] and active_view(db) == {}


def test_set_auto_renew_toggles_and_credits_cannot_be_switched_off(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "x", 100, "ALL_1M")
    assert db.standingSubscriptions(1)[0]["autoRenew"] is False
    assert db.setAutoRenew(1, "all", True) is True and db.standingSubscriptions(1)[0]["autoRenew"] is True
    assert db.setAutoRenew(1, "ALL", False) is True and db.standingSubscriptions(1)[0]["autoRenew"] is False
    fund(db, 2, 100)
    db.subscribeToScan(2, "X_CR", 31, "CREDITS")
    assert db.setAutoRenew(2, "X_CR", False) is False
    assert db.standingSubscriptions(2)[0]["autoRenew"] is True
