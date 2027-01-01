"""Owner plan-config overrides must reach every price a user sees or pays (offline, stub DB)."""
from unittest.mock import MagicMock

from PKDevTools.classes.UserSubscriptions import PKSubscriptionModel as M
from PKDevTools.classes.UserSubscriptions import PKUserSusbscriptions as U


def db(cfg):
    m = MagicMock()
    m.getPlanConfig.return_value = cfg
    return m


def test_defaults_when_no_override():
    prices = U.livePrices(db({}))
    assert prices[M.All_Scans_1_Week] == 600 and prices[M.One_Reg_Scan_Alerts_1_Day] == 31


def test_override_applies_to_price_and_validity():
    cfg = {"ALL_1W": {"price": 500.0, "validityDays": 10}, "DAILY": {"price": 35.0, "validityDays": None}}
    d = db(cfg)
    assert U.livePrices(d)[M.All_Scans_1_Week] == 500.0
    assert U.livePrices(d)[M.One_Reg_Scan_Alerts_1_Day] == 35.0
    assert U.liveValidityDays(M.All_Scans_1_Week, d) == 10
    assert U.liveValidityDays(M.All_Scans_1_Month, d) == 30
    assert U.formatPrice(500.0) == "500" and U.formatPrice(35.5) == "35.5"


def test_payment_amount_matches_the_live_price_not_the_old_one(monkeypatch):
    cfg = {"ALL_1W": {"price": 500.0, "validityDays": None}}
    monkeypatch.setattr(U, "_planConfig", classmethod(lambda cls, dbManager=None: cfg))
    assert U.subscriptionModelFromValue(500) == M.All_Scans_1_Week   # new price
    assert U.subscriptionModelFromValue(600) == M.All_Scans_1_Week   # old price still covers the week (600 >= 500, < 2000)
    assert U.subscriptionModelFromValue(130) == M.All_Scans_1_Day
    assert U.subscriptionModelFromValue(10) == M.No_Subscription
    assert U.subscriptionModelFromValue("junk") == M.No_Subscription


def test_displayed_price_list_follows_the_override(monkeypatch):
    monkeypatch.setattr(U, "_planConfig", classmethod(lambda cls, dbManager=None: {"ALL_1Y": {"price": 20000.0}}))
    shown = U().subscriptionKeyValuePairs
    assert shown["All_Scans_1_Year"] == "20000" and shown["All_Scans_1_Day"] == "130" and shown["No_Subscription"] == "0"


def test_unreadable_db_falls_back_to_defaults():
    broken = MagicMock()
    broken.getPlanConfig.side_effect = RuntimeError("turso down")
    assert U.livePrices(broken)[M.All_Scans_1_Year] == 22000
