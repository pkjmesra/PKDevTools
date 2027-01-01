"""Plan-PDF keyring round trip (historical intraday needs one paid key per day)."""
import pytest

pikepdf = pytest.importorskip("pikepdf")

from PKDevTools.classes import Archiver
from PKDevTools.classes.Pikey import PKPikey


def test_keyring_round_trip_and_legacy_pdf_has_none(tmp_path, monkeypatch):
    monkeypatch.setattr(Archiver, "get_user_data_dir", lambda: str(tmp_path))
    ring = {"2027-01-01": "pk1", "2026-12-31": "pk0"}
    assert PKPikey.createFile("42", "otp123456789", "42", baseDataKey="b", paidDataKey="p1", paidKeyring=ring)
    assert PKPikey.readPaidKeyring("42", "otp123456789") == ring
    assert PKPikey.readDataKeys("42", "otp123456789") == ("b", "p1")
    assert PKPikey.readPaidKeyring("42", "wrong-password") == {}
    assert PKPikey.createFile("43", "otp123456789", "43", baseDataKey="b")
    assert PKPikey.readPaidKeyring("43", "otp123456789") == {}
