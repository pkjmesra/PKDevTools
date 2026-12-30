"""Offline unit tests for PKDataCrypto, AES-256 PKPikey data keys, and DBManager datakeys."""
import sqlite3
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from PKDevTools.classes import PlanClaim as PC
from PKDevTools.classes.DBManager import DBManager
from PKDevTools.classes.Pikey import PKPikey
from PKDevTools.classes.PKDataCrypto import (
    OTP_ALPHABET,
    PKDataCrypto,
)


def test_generate_otp_and_format_validation():
    for length in (12, 14, 16):
        otp = PKDataCrypto.generateOTP(length)
        assert len(otp) == length
        assert all(ch in OTP_ALPHABET for ch in otp)
        assert PKDataCrypto.isValidOTPFormat(otp, allowLegacyNumeric=False)

    assert PKDataCrypto.generateOTP() != PKDataCrypto.generateOTP()
    with pytest.raises(ValueError):
        PKDataCrypto.generateOTP(11)
    with pytest.raises(ValueError):
        PKDataCrypto.generateOTP(17)

    assert PKDataCrypto.isValidOTPFormat("123456", allowLegacyNumeric=True)
    assert not PKDataCrypto.isValidOTPFormat("123456", allowLegacyNumeric=False)
    assert not PKDataCrypto.isValidOTPFormat("0")
    assert not PKDataCrypto.isValidOTPFormat("")
    assert not PKDataCrypto.isValidOTPFormat("abc-1234567890")


def test_aes_gcm_roundtrip_and_tamper_detection():
    dek = PKDataCrypto.generateDEK()
    other_dek = PKDataCrypto.generateDEK()
    payload = {"RELIANCE": [100.0, 102.5]}

    blob = PKDataCrypto.encryptPickle(payload, dek, aad=b"2026-12-30:paid")
    assert PKDataCrypto.isEncryptedPayload(blob)
    assert PKDataCrypto.decryptPickle(blob, dek, aad=b"2026-12-30:paid") == payload

    with pytest.raises(ValueError):
        PKDataCrypto.decryptPickle(blob, other_dek, aad=b"2026-12-30:paid")
    with pytest.raises(ValueError):
        PKDataCrypto.decryptPickle(blob, dek, aad=b"wrong-aad")
    tampered = bytearray(blob)
    tampered[-1] ^= 0x01
    with pytest.raises(ValueError):
        PKDataCrypto.decryptPickle(bytes(tampered), dek, aad=b"2026-12-30:paid")


def test_split_and_merge_base_and_delta():
    dates_full = pd.to_datetime(["2026-12-28", "2026-12-29", "2026-12-30"])
    dates_old = pd.to_datetime(["2026-12-28", "2026-12-29"])
    dates_ipo = pd.to_datetime(["2026-12-30"])

    original = {
        "INFY": pd.DataFrame({"Close": [1500.0, 1510.0, 1525.0]}, index=dates_full),
        "HALTED": pd.DataFrame({"Close": [50.0, 51.0]}, index=dates_old),
        "NEWIPO": pd.DataFrame({"Close": [200.0]}, index=dates_ipo),
    }

    base, delta, latest = PKDataCrypto.splitBaseAndDelta(original)
    assert latest == "2026-12-30"
    assert set(base.keys()) == {"INFY", "HALTED"}
    assert set(delta.keys()) == {"INFY", "NEWIPO"}
    for df in base.values():
        assert (pd.to_datetime(df.index).strftime("%Y-%m-%d") < latest).all()
    for df in delta.values():
        assert (pd.to_datetime(df.index).strftime("%Y-%m-%d") == latest).all()

    merged = PKDataCrypto.mergeBaseAndDelta(base, delta)
    assert set(merged.keys()) == set(original.keys())
    for sym in original:
        pd.testing.assert_frame_equal(merged[sym], original[sym])


def test_aes256_pdf_encrypts_metadata_and_data_keys(tmp_path, monkeypatch):
    monkeypatch.setattr("PKDevTools.classes.Archiver.get_user_data_dir", lambda: str(tmp_path))
    priv, _ = PC.generateKeyPair()
    claim = PC.issue(42, 2000, "2027-01-30", ["ALL"], "All_Scans_1_Month", privateKey=priv)
    otp = PKDataCrypto.generateOTP(16)
    base_dek = PKDataCrypto.generateDEK()
    paid_dek = PKDataCrypto.generateDEK()

    # Paid PDF: carries claim + base + paid keys
    assert PKPikey.createFile("42", otp, "PKScreener", claim=claim, baseDataKey=base_dek, paidDataKey=paid_dek)
    raw_pdf = (tmp_path / "42.pdf").read_bytes()
    assert base_dek.encode() not in raw_pdf
    assert paid_dek.encode() not in raw_pdf
    assert claim.encode() not in raw_pdf

    assert PKPikey.readClaim("42", otp) == claim
    assert PKPikey.readDataKeys("42", otp) == (base_dek, paid_dek)
    assert PKPikey.readDataKeys("42", PKDataCrypto.generateOTP(16)) == (None, None)

    # Free/Trial PDF: carries base key only
    free_otp = PKDataCrypto.generateOTP(12)
    assert PKPikey.createFile("43", free_otp, "PKScreener", claim=claim, baseDataKey=base_dek)
    assert PKPikey.readDataKeys("43", free_otp) == (base_dek, None)


def test_dbmanager_datakeys_and_alphanumeric_otp(tmp_path):
    db_file = tmp_path / "test.db"
    mgr = DBManager.__new__(DBManager)
    mgr.url = None
    mgr.token = None
    mgr.libsql_available = False
    mgr.sqliteSync = None
    mgr.sqlitePath = str(db_file)
    mgr.conn = sqlite3.connect(str(db_file))
    for ddl in DBManager._SQLITE_SCHEMA:
        mgr.conn.execute(ddl)
    mgr.conn.commit()

    DBManager._dataKeysSchemaReadyFor.clear()
    base1, paid1 = PKDataCrypto.generateDEK(), PKDataCrypto.generateDEK()
    base2, paid2 = PKDataCrypto.generateDEK(), PKDataCrypto.generateDEK()
    assert mgr.saveDataKeys("2026-12-29", base1, paid1)
    assert mgr.saveDataKeys("2026-12-30", base2, paid2)
    assert mgr.getDataKeys("2026-12-29") == {"date": "2026-12-29", "baseKey": base1, "paidKey": paid1}
    assert mgr.getDataKeys() == {"date": "2026-12-30", "baseKey": base2, "paidKey": paid2}

    # Validate 16-char alphanumeric OTP stored in users.lastotp
    alnum_otp = PKDataCrypto.generateOTP(16)
    mgr.conn.execute(
        "INSERT INTO users(userid, username, totptoken, lastotp) VALUES (?, ?, ?, ?)",
        (99, "alice", "JBSWY3DPEHPK3PXP", alnum_otp),
    )
    mgr.conn.commit()
    assert mgr.validateOTP(99, alnum_otp) is True
    assert mgr.validateOTP(99, PKDataCrypto.generateOTP(16)) is False
    mgr.conn.close()