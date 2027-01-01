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
CREATE TABLE users(userid INTEGER PRIMARY KEY, otpvaliduntil TEXT, subscriptionmodel TEXT);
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
    DBManager._planConfigSchemaReadyFor.clear()
    c = sqlite3.connect(":memory:")
    c.executescript(SCHEMA)
    yield c
    DBManager._schemaReadyFor.clear()
    DBManager._planConfigSchemaReadyFor.clear()


@pytest.fixture
def db(conn):
    return SqliteDBManager(conn)


@pytest.fixture
def no_settlement(monkeypatch):
    """The reset normally reverses no-alert one-day charges first (tested separately below);
    these older tests are about plan persistence/charging, so they turn that step off."""
    monkeypatch.setattr(DBManager, "refundUnalertedCharges", lambda self, today=None: [])


REAL_IS_TRADING_DAY = DBManager._isTradingDay      # captured before any test patches it


@pytest.fixture(autouse=True)
def every_day_is_a_trading_day(monkeypatch):
    """The older tests use dates relative to today, which may be a weekend or holiday when they run.
    The trading-day rule has its own tests (which restore the real check) further down."""
    monkeypatch.setattr(DBManager, "_isTradingDay", staticmethod(lambda ymd: True))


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


def test_all_scans_plan_is_not_bought_twice_and_single_scans_are_free(db):
    fund(db, 1, 5000)
    assert db.subscribeToScan(1, "ignored", 600, "ALL_1W") == ("SUBSCRIBED", 4400)
    assert db.subscribeToScan(1, "ignored", 2000, "ALL_1M") == ("ALREADY_SUBSCRIBED", 4400)
    # a single scan is covered by the plan at no extra charge, but is still registered so the
    # user receives alerts only for the scans they explicitly subscribed to
    assert db.subscribeToScan(1, "X_12_23", 31, "DAILY") == ("SUBSCRIBED", 4400)
    assert balance(db, 1) == 4400
    assert db.subscribeToScan(1, "X_12_23", 31, "DAILY") == ("ALREADY_SUBSCRIBED", 4400)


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

@pytest.mark.usefixtures("no_settlement")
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


@pytest.mark.usefixtures("no_settlement")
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


@pytest.mark.usefixtures("no_settlement")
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
    assert db.restoreStandingSubscriptions() == {"restored": [], "expired": [], "lapsed": [], "renewed": [], "failed": []}
    assert active_view(db) == {}


# ---------- auto-renew combined with any plan ----------

@pytest.mark.parametrize("plan,days", [("DAILY", 1), ("ALL_1D", 1), ("ALL_1W", 7), ("ALL_1M", 30), ("ALL_6M", 182), ("ALL_1Y", 365)])
@pytest.mark.usefixtures("no_settlement")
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


@pytest.mark.usefixtures("no_settlement")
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


# ---------- reversal of charges that bought no alerts ----------

def alert(db, userId, scanId, day=None, time="12:00:00"):
    db.execute_query("INSERT INTO alertssummary(userId, scannerId, timestamp) VALUES (?,?,?)",
                     (userId, scanId, f"{day or ymd()} {time}"), commit=True)


def test_cancel_before_any_alert_reverses_the_only_subscription_charge(db):
    fund(db, 1, 100)
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    out = db.cancelScanSubscription(1, "x_a")
    assert out == {"removed": True, "refunded": 31, "balance": 100, "remaining": []}
    assert balance(db, 1) == 100 and db.standingSubscriptions(1) == [] and db.usersForScannerJobId("X_A") == []


def test_cancel_after_an_alert_keeps_the_charge(db):
    fund(db, 1, 100)
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    alert(db, 1, "X_A", time="23:59:59")  # after the charge, whatever the clock says
    out = db.cancelScanSubscription(1, "X_A")
    assert out["removed"] is True and out["refunded"] == 0 and out["balance"] == 69
    assert db.usersForScannerJobId("X_A") == []


def test_an_alert_from_before_the_purchase_does_not_count(db):
    fund(db, 1, 100)
    alert(db, 1, "X_OLD", time="00:00:01")
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    assert db.cancelScanSubscription(1, "X_A")["refunded"] == 31


def test_cancel_is_not_reversed_when_another_scan_is_still_subscribed(db):
    fund(db, 1, 100)
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    db.subscribeToScan(1, "X_B", 31, "DAILY")
    out = db.cancelScanSubscription(1, "X_A")
    assert out["refunded"] == 0 and out["remaining"] == ["X_B"] and out["balance"] == 38
    out = db.cancelScanSubscription(1, "X_B")  # now it is the only one, still no alert
    assert out["refunded"] == 31 and out["balance"] == 69


def test_cancelling_a_package_before_any_alert_reverses_its_full_price(db):
    fund(db, 1, 3000)
    db.subscribeToScan(1, "x", 2000, "ALL_1M")
    out = db.cancelScanSubscription(1, "ALL")
    assert out["refunded"] == 2000 and out["balance"] == 3000


def test_cancel_twice_reverses_once(db):
    fund(db, 1, 100)
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    assert db.cancelScanSubscription(1, "X_A")["refunded"] == 31
    assert db.cancelScanSubscription(1, "X_A")["refunded"] == 0
    assert balance(db, 1) == 100


def test_day_with_no_alert_is_reversed_at_the_close_for_every_charge(db):
    fund(db, 1, 500)
    fund(db, 2, 500)
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    db.subscribeToScan(1, "X_B", 40, "DAILY")
    db.subscribeToScan(2, "x", 130, "ALL_1D")
    done = db.refundUnalertedCharges()
    assert sorted((d["userId"], d["scannerId"], d["amount"]) for d in done) == [(1, "X_A", 31), (1, "X_B", 40), (2, "ALL", 130)]
    assert balance(db, 1) == 500 and balance(db, 2) == 500
    assert all(set(d) >= {"balance", "remaining", "day"} for d in done)


def test_a_single_alert_keeps_all_of_that_users_charges_for_the_day(db):
    fund(db, 1, 500)
    fund(db, 2, 500)
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    db.subscribeToScan(1, "X_B", 40, "DAILY")
    db.subscribeToScan(2, "X_A", 31, "DAILY")
    alert(db, 1, "X_B")  # one alert, for only one of user 1's scans
    done = db.refundUnalertedCharges()
    assert [(d["userId"], d["scannerId"]) for d in done] == [(2, "X_A")]
    assert balance(db, 1) == 429 and balance(db, 2) == 500


def test_settlement_twice_reverses_once(db):
    fund(db, 1, 500)
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    assert len(db.refundUnalertedCharges()) == 1
    assert db.refundUnalertedCharges() == []
    assert balance(db, 1) == 500


def test_auto_reversal_then_user_cancel_reverses_only_once(db):
    fund(db, 1, 500)
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    assert len(db.refundUnalertedCharges()) == 1           # at the close
    out = db.cancelScanSubscription(1, "X_A")              # then the user stops it
    assert out["refunded"] == 0 and out["balance"] == 500 and out["removed"] is True


def test_user_cancel_then_settlement_reverses_only_once(db):
    fund(db, 1, 500)
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    assert db.cancelScanSubscription(1, "X_A")["refunded"] == 31
    assert db.refundUnalertedCharges() == [] and balance(db, 1) == 500


def test_reset_settles_before_dropping_the_days_plans(db):
    fund(db, 1, 500)
    db.subscribeToScan(1, "X_A", 31, "DAILY")
    db.resetScannerJobs()
    assert balance(db, 1) == 500 and db.standingSubscriptions(1) == []


def test_long_packages_are_not_reversed_at_the_close(db):
    fund(db, 1, 3000)
    db.subscribeToScan(1, "x", 600, "ALL_1W")
    assert db.refundUnalertedCharges() == [] and balance(db, 1) == 2400


def test_credits_day_charge_is_reversed_when_no_alert_and_charged_again_the_next_morning(db):
    fund(db, 1, 100)
    db.subscribeToScan(1, "X_CR", 31, "CREDITS")
    assert len(db.refundUnalertedCharges()) == 1 and balance(db, 1) == 100
    db.resetScannerJobs()
    out = db.restoreStandingSubscriptions(today=ymd(1))  # next morning: a fresh charge, a fresh chance
    assert out["restored"] == [(1, "X_CR")] and balance(db, 1) == 69
    assert db.standingSubscriptions(1)[0]["refunded"] is False
    assert len(db.refundUnalertedCharges(today=ymd(1))) == 1 and balance(db, 1) == 100


def test_a_charge_for_a_future_day_is_not_settled_early(db):
    fund(db, 1, 100)
    db.subscribeToScan(1, "X_CR", 31, "CREDITS", chargedFor=ymd(2))
    assert db.refundUnalertedCharges() == []
    assert len(db.refundUnalertedCharges(today=ymd(2))) == 1


def test_auto_renewed_package_charge_is_reversed_if_the_renewed_day_had_no_alert(db):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "x", 130, "ALL_1D", today=ymd(-1), autoRenew=True)
    alert(db, 1, "X_A", day=ymd(-1))  # yesterday was alerted, so yesterday's charge stands
    db.resetScannerJobs()
    assert balance(db, 1) == 870
    assert db.restoreStandingSubscriptions(today=ymd())["renewed"] == [(1, "ALL", 130)]
    assert balance(db, 1) == 740
    assert len(db.refundUnalertedCharges()) == 1 and balance(db, 1) == 870


def test_owner_validity_override_applies_to_new_purchases(db):
    fund(db, 1, 5000)
    assert db.setPlanConfig("ALL_1W", price=500, validityDays=10)
    start = ymd()
    assert db.subscribeToScan(1, "x", 500, "ALL_1W", today=start) == ("SUBSCRIBED", 4500)
    assert db.standingSubscriptions(1)[0]["validUntil"] == ymd(9)   # 10 days inclusive, not the default 7


# ---- charging only happens on market days -------------------------------------------------------
@pytest.fixture
def real_trading_day_rule(monkeypatch):
    """Weekday rule for real; no holiday list (it would need the network)."""
    monkeypatch.setattr(DBManager, "_isTradingDay", staticmethod(REAL_IS_TRADING_DAY))
    monkeypatch.setattr(DBManager, "_localHolidayDates", staticmethod(lambda: None))   # no file: network path
    monkeypatch.setattr(PKDateUtilities, "isHoliday", staticmethod(lambda d=None: (False, None)))


FRI, SAT, SUN, MON = "2027-01-08", "2027-01-09", "2027-01-10", "2027-01-11"


@pytest.mark.parametrize("plan,scan", [("CREDITS", "X_12_7_4"), ("ALL_1D", "ALL"), ("DAILY", "X_1")])
def test_weekend_never_charges_an_auto_renew_plan_and_monday_charges_once(db, no_settlement, real_trading_day_rule, plan, scan):
    fund(db, 1, 1000)
    assert db.subscribeToScan(1, scan, 100, plan, today=FRI, autoRenew=True,
                              chargedFor=FRI if plan == "CREDITS" else None)[0] == "SUBSCRIBED"
    balance = db.alertsForUser(1).balance
    for day in (SAT, SUN):
        out = db.restoreStandingSubscriptions(today=day, charge=True)
        assert out["renewed"] == [] and out["lapsed"] == []
        assert db.alertsForUser(1).balance == balance          # nothing taken on a weekend
        assert len(db.standingSubscriptions(1)) == 1           # and the plan is still there
    out = db.restoreStandingSubscriptions(today=MON, charge=True)
    assert out["lapsed"] == [] and out["expired"] == []
    assert db.alertsForUser(1).balance == balance - 100        # exactly one day, on the market day
    db.restoreStandingSubscriptions(today=MON, charge=True)    # bot restart the same morning
    assert db.alertsForUser(1).balance == balance - 100


def test_a_short_balance_over_a_weekend_no_longer_lapses_the_plan(db, no_settlement, real_trading_day_rule):
    """The reported bug: 3 calendar-day charges (Sat, Sun, Mon) against a balance that covers 2 market days."""
    fund(db, 1, 250)
    assert db.subscribeToScan(1, "X_12_7_4", 100, "CREDITS", today=FRI, autoRenew=True, chargedFor=FRI)[0] == "SUBSCRIBED"
    for day in (SAT, SUN, MON):
        out = db.restoreStandingSubscriptions(today=day, charge=True)
        assert out["lapsed"] == []
    assert [s["scannerId"] for s in db.standingSubscriptions(1)] == ["X_12_7_4"]
    assert db.alertsForUser(1).balance == 50                   # Fri + Mon only


def test_holiday_is_not_a_charging_day(db, no_settlement, monkeypatch):
    monkeypatch.setattr(DBManager, "_isTradingDay", staticmethod(REAL_IS_TRADING_DAY))
    monkeypatch.setattr(DBManager, "_localHolidayDates", staticmethod(lambda: None))
    monkeypatch.setattr(PKDateUtilities, "isHoliday", staticmethod(lambda d=None: (True, "Republic Day")))
    fund(db, 1, 500)
    db.subscribeToScan(1, "ALL", 100, "ALL_1D", today=FRI, autoRenew=True)
    assert db.restoreStandingSubscriptions(today=MON, charge=True)["renewed"] == []
    assert db.alertsForUser(1).balance == 400


def test_unreadable_holiday_list_does_not_stop_a_weekday_charge(db, no_settlement, monkeypatch):
    monkeypatch.setattr(DBManager, "_isTradingDay", staticmethod(REAL_IS_TRADING_DAY))
    monkeypatch.setattr(DBManager, "_localHolidayDates", staticmethod(lambda: None))
    def boom(d=None):
        raise RuntimeError("no network")
    monkeypatch.setattr(PKDateUtilities, "isHoliday", staticmethod(boom))
    assert DBManager._isTradingDay(MON) is True
    assert DBManager._isTradingDay(SAT) is False


# ---- NSE holidays from the checked-out nse-holidays.json ---------------------------------------
def _write_holidays(root, dates):
    import json
    d = root / ".github" / "dependencies"
    d.mkdir(parents=True)
    (d / "nse-holidays.json").write_text(json.dumps(
        {"CM": [{"tradingDate": x, "weekDay": "", "description": "t", "morning_session": None,
                 "evening_session": None, "Sr_no": i} for i, x in enumerate(dates, 1)],
         "CM2026": [{"tradingDate": "11-Jan-2027"}]}))          # other keys must be ignored


@pytest.fixture
def holiday_file(tmp_path, monkeypatch):
    monkeypatch.setattr(DBManager, "_isTradingDay", staticmethod(REAL_IS_TRADING_DAY))
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
    monkeypatch.delenv(DBManager.HOLIDAYS_FILE_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    def network_must_not_be_used(d=None):
        raise AssertionError("the network holiday list was used although the file exists")
    monkeypatch.setattr(PKDateUtilities, "isHoliday", staticmethod(network_must_not_be_used))
    return tmp_path


def test_holiday_in_the_checked_out_file_is_not_a_trading_day(holiday_file):
    _write_holidays(holiday_file, ["12-Jan-2027", "26-Jan-2027"])
    assert DBManager._isTradingDay("2027-01-12") is False      # Tuesday, listed
    assert DBManager._isTradingDay("2027-01-26") is False
    assert DBManager._isTradingDay("2027-01-13") is True       # Wednesday, not listed
    assert DBManager._isTradingDay("2027-01-11") is True       # only in CM2026, which is ignored
    assert DBManager._isTradingDay("2027-01-16") is False      # Saturday


def test_charging_skips_a_holiday_from_the_file_and_resumes_next_day(db, no_settlement, holiday_file):
    _write_holidays(holiday_file, [MON_HOLIDAY := "11-Jan-2027"])
    fund(db, 1, 500)
    db.subscribeToScan(1, "ALL", 100, "ALL_1D", today=FRI, autoRenew=True)
    assert db.restoreStandingSubscriptions(today="2027-01-11", charge=True)["renewed"] == []
    assert db.alertsForUser(1).balance == 400
    assert db.restoreStandingSubscriptions(today="2027-01-12", charge=True)["renewed"] == [(1, "ALL", 100)]
    assert db.alertsForUser(1).balance == 300


def test_holidays_file_location_can_be_given_by_environment(tmp_path, monkeypatch):
    import json
    monkeypatch.chdir(tmp_path)
    f = tmp_path / "elsewhere.json"
    f.write_text(json.dumps({"CM": [{"tradingDate": "14-Jan-2027"}]}))
    monkeypatch.setenv(DBManager.HOLIDAYS_FILE_ENV, str(f))
    assert DBManager._localHolidayDates() == {"2027-01-14"}


def test_missing_or_broken_file_falls_back_to_the_network_list(tmp_path, monkeypatch):
    monkeypatch.setattr(DBManager, "_isTradingDay", staticmethod(REAL_IS_TRADING_DAY))
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
    monkeypatch.delenv(DBManager.HOLIDAYS_FILE_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(PKDateUtilities, "isHoliday", staticmethod(lambda d=None: (True, "Network holiday")))
    assert DBManager._localHolidayDates() is None
    assert DBManager._isTradingDay("2027-01-12") is False      # decided by the network list
    (tmp_path / ".github" / "dependencies").mkdir(parents=True)
    (tmp_path / ".github" / "dependencies" / "nse-holidays.json").write_text("{not json")
    assert DBManager._localHolidayDates() is None
    assert DBManager._isTradingDay("2027-01-12") is False


# ---- a transient error is reported, never silently dropped -------------------------------------
def test_a_transient_error_is_reported_and_the_next_call_renews_exactly_once(db, no_settlement, monkeypatch):
    fund(db, 1, 1000)
    db.subscribeToScan(1, "ALL", 100, "ALL_1D", today=FRI, autoRenew=True)
    real, calls = DBManager._renewTerm, {"n": 0}

    def flaky(self, *a, **k):            # _renewTerm turns a DB error into "ERROR"
        calls["n"] += 1
        return "ERROR" if calls["n"] == 1 else real(self, *a, **k)
    monkeypatch.setattr(DBManager, "_renewTerm", flaky)
    first = db.restoreStandingSubscriptions(today=MON, charge=True)
    assert first["failed"] == [(1, "ALL")] and first["renewed"] == []      # visible, not "nothing to do"
    assert db.alertsForUser(1).balance == 900                              # untouched, still subscribed
    assert len(db.standingSubscriptions(1)) == 1
    second = db.restoreStandingSubscriptions(today=MON, charge=True)
    assert second["failed"] == [] and second["renewed"] == [(1, "ALL", 100)]
    assert db.alertsForUser(1).balance == 800
    third = db.restoreStandingSubscriptions(today=MON, charge=True)        # and never twice
    assert third["renewed"] == [] and db.alertsForUser(1).balance == 800


def test_an_unexpected_exception_for_one_user_does_not_stop_the_others(db, no_settlement, monkeypatch):
    fund(db, 1, 1000)
    fund(db, 2, 1000)
    db.subscribeToScan(1, "ALL", 100, "ALL_1D", today=FRI, autoRenew=True)
    db.subscribeToScan(2, "ALL", 100, "ALL_1D", today=FRI, autoRenew=True)
    real = DBManager._renewTerm

    def boom(self, userID, *a, **k):
        if userID == 1:
            raise RuntimeError("database is locked")
        return real(self, userID, *a, **k)
    monkeypatch.setattr(DBManager, "_renewTerm", boom)
    out = db.restoreStandingSubscriptions(today=MON, charge=True)
    assert out["failed"] == [(1, "ALL")]
    assert out["renewed"] == [(2, "ALL", 100)]


# ---- the charging helpers report a database error instead of crashing ----------------------------
class _BrokenCursorConn:
    """A connection whose cursor() fails, like a locked or dropped database."""
    def __init__(self, real):
        self._real = real

    def cursor(self):
        raise RuntimeError("database is locked")

    def rollback(self):
        self._real.rollback()

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.parametrize("call", [
    lambda d: d._chargeCreditsDay(1, "X_1", 100, MON),
    lambda d: d._renewTerm(1, "ALL", 100, "ALL_1D", MON),
])
def test_charging_helpers_return_error_on_a_database_failure(db, conn, call, caplog):
    fund(db, 1, 500)
    db.conn = _BrokenCursorConn(conn)
    with caplog.at_level("WARNING"):
        assert call(db) == "ERROR"            # used to be a NameError in the except block
    assert db.alertsForUser is not None       # the manager is still usable
