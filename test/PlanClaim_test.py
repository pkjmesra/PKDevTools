"""PlanClaim signing, the claim inside the OTP PDF, and the alert-plan -> model grant. No network/DB."""
import os
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

from PKDevTools.classes import PlanClaim as PC
from PKDevTools.classes.Pikey import PKPikey
from PKDevTools.classes.UserSubscriptions import PKUserSusbscriptions

PRIV, PUB = PC.generateKeyPair()
TODAY = "2026-12-24"


def test_roundtrip_ok():
    token = PC.issue(7, 600, "2026-12-30", ["ALL"], "All_Scans_1_Week", privateKey=PRIV)
    status, claim = PC.verify(token, 7, today=TODAY, publicKeyB64=PUB)
    assert status == PC.OK and claim["m"] == 600 and claim["s"] == ["ALL"]


def test_tampered_wrong_key_wrong_user_expired_missing():
    token = PC.issue(7, 31, "2026-12-24", ["X_12_9"], privateKey=PRIV)
    body, sig = token.split(".")
    forged = PC._b64e(PC._b64d(body).replace(b'"m":31', b'"m":22000')) + "." + sig
    assert PC.verify(forged, 7, TODAY, PUB)[0] == PC.BAD_SIGNATURE
    assert PC.verify(token, 7, TODAY, PC.generateKeyPair()[1])[0] == PC.BAD_SIGNATURE
    assert PC.verify(token, 8, TODAY, PUB)[0] == PC.WRONG_USER
    assert PC.verify(token, 7, "2026-12-25", PUB)[0] == PC.EXPIRED
    assert PC.verify(None, 7, TODAY, PUB)[0] == PC.MISSING
    assert PC.verify("garbage", 7, TODAY, PUB)[0] == PC.BAD_SIGNATURE


def test_no_signing_key_issues_nothing(monkeypatch):
    monkeypatch.delenv("PK_PLAN_SIGNING_KEY", raising=False)
    assert PC.issue(1, 31, TODAY) is None


def test_claim_lives_in_password_protected_pdf(tmp_path, monkeypatch):
    monkeypatch.setattr("PKDevTools.classes.Archiver.get_user_data_dir", lambda: str(tmp_path))
    token = PC.issue(7, 130, TODAY, ["ALL"], privateKey=PRIV)
    assert PKPikey.createFile("7", "123456", "PKScreener", claim=token)
    assert PKPikey.readClaim("7", "123456") == token
    assert PKPikey.readClaim("7", "000000") is None          # wrong OTP reveals nothing
    assert PKPikey.createFile("8", "111111", "PKScreener")  # legacy PDF without a claim
    assert PKPikey.readClaim("8", "111111") is None


def _db(jobs, standing=()):
    db = MagicMock()
    db.alertsForUser.return_value = NS(scannerJobs=jobs)
    db.standingSubscriptions.return_value = list(standing)
    return db


def test_entitlement_from_alert_tables():
    user = NS(userid=5)
    ent = PKUserSusbscriptions.alertEntitlement
    assert ent(user, _db([]), TODAY) is None
    assert ent(user, _db(["X_12_9_2.5"]), TODAY) == (31, TODAY, ["X_12_9_2.5"])
    assert ent(user, _db(["P_1_5_12"]), TODAY) == (40, TODAY, ["P_1_5_12"])
    assert ent(user, _db(["ALL"]), TODAY) == (130, TODAY, ["ALL"])
    month = [{"scannerId": "ALL", "plan": "ALL_1M", "validUntil": "2027-01-22"}]
    assert ent(user, _db(["ALL"], month), TODAY) == (2000, "2027-01-22", ["ALL"])


def test_grant_sets_model_without_touching_balance():
    user = NS(userid=5, subscriptionmodel="0", otpvaliduntil="")
    db = _db(["X_12_9_2.5"])
    assert PKUserSusbscriptions.grantFromAlertPlans(user, db) is True
    assert user.subscriptionmodel == "31"
    assert db.updateUserModel.call_count == 2
    db.topUpAlertSubscriptionBalance.assert_not_called()
    # A longer paid model is never downgraded
    big = NS(userid=5, subscriptionmodel="22000", otpvaliduntil="2099-01-01")
    assert PKUserSusbscriptions.grantFromAlertPlans(big, db) is False


def test_emergency_pdf_carries_a_free_claim(monkeypatch, tmp_path):
    """The OTP PDF made for a free user holds a signed plan-0 claim (identity only, nothing premium)."""
    from unittest.mock import patch
    from PKDevTools.classes.DBManager import LocalOTPCache
    monkeypatch.setenv("PK_PLAN_SIGNING_KEY", PRIV)
    monkeypatch.setattr("PKDevTools.classes.Archiver.get_user_data_dir", lambda: str(tmp_path))
    LocalOTPCache._instance = None
    captured = {}

    def fake_create(name, key, owner, claim=None):
        captured["claim"] = claim
        return False  # stop before any network/commit work

    with patch("PKDevTools.classes.Pikey.PKPikey.createFile", side_effect=fake_create):
        LocalOTPCache().generate_emergency_otp_with_pdf(77, "u")
    status, claim = PC.verify(captured["claim"], 77, publicKeyB64=PUB)
    assert status == PC.OK and claim["m"] == 0
