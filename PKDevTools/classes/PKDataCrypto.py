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
"""
Envelope-encryption helpers for Base (T-1)  Delta (T) market data and
high-entropy alphanumeric OTP generation.

Wire format for encrypted payloads:
    MAGIC (5 bytes: b"PKENC") | VERSION (1 byte: 0x01) | NONCE (12 bytes) | AES-256-GCM ciphertext+tag
"""
import base64
import pickle
import re
import secrets

MAGIC = b"PKENC"
VERSION = 1
NONCE_LEN = 12
KEY_LEN = 32

# Unambiguous alphanumeric alphabet (excludes 0/O/1/l/I to avoid manual entry errors).
# 12 chars ~= 69.4 bits of entropy; 16 chars ~= 92.5 bits of entropy.
OTP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"
MIN_OTP_LENGTH = 12
MAX_OTP_LENGTH = 16
DEFAULT_OTP_LENGTH = 16

_ALNUM_OTP_RE = re.compile(r"^[A-Za-z0-9]{12,16}$")
_LEGACY_NUMERIC_OTP_RE = re.compile(r"^[0-9]{6,10}$")


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    s = str(text).strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class PKDataCrypto:
    @staticmethod
    def generateOTP(length: int = DEFAULT_OTP_LENGTH) -> str:
        """Generate a cryptographically random 12-16 character alphanumeric OTP."""
        if not (MIN_OTP_LENGTH <= int(length) <= MAX_OTP_LENGTH):
            raise ValueError(
                f"OTP length must be between {MIN_OTP_LENGTH} and {MAX_OTP_LENGTH}, got {length}"
            )
        return "".join(secrets.choice(OTP_ALPHABET) for _ in range(int(length)))

    @staticmethod
    def isValidOTPFormat(otp, allowLegacyNumeric: bool = True) -> bool:
        """Validate OTP format (12-16 alphanumeric chars; optionally 6-10 digits during rollout)."""
        if otp is None:
            return False
        s = str(otp).strip()
        if not s or s == "0":
            return False
        if _ALNUM_OTP_RE.fullmatch(s):
            return True
        if allowLegacyNumeric and _LEGACY_NUMERIC_OTP_RE.fullmatch(s):
            return int(s) > 0
        return False

    @staticmethod
    def generateDEK() -> str:
        """Generate a fresh 256-bit Data Encryption Key encoded as base64url."""
        return _b64e(secrets.token_bytes(KEY_LEN))

    @staticmethod
    def isEncryptedPayload(blob: bytes) -> bool:
        """Return True if ``blob`` starts with the PKENC header."""
        return isinstance(blob, (bytes, bytearray, memoryview)) and bytes(blob[: len(MAGIC)]) == MAGIC

    @staticmethod
    def encryptBytes(plaintext: bytes, dekB64: str, aad: bytes = b"") -> bytes:
        """Encrypt raw bytes with AES-256-GCM using a base64url 32-byte DEK."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key = _b64d(dekB64)
        if len(key) != KEY_LEN:
            raise ValueError(f"DEK must decode to {KEY_LEN} bytes, got {len(key)}")
        nonce = secrets.token_bytes(NONCE_LEN)
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad if aad else None)
        return MAGIC + bytes([VERSION]) + nonce + ciphertext

    @staticmethod
    def decryptBytes(blob: bytes, dekB64: str, aad: bytes = b"") -> bytes:
        """Decrypt a PKENC AES-256-GCM payload strictly in memory."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        header_len = len(MAGIC) + 1 + NONCE_LEN
        if not PKDataCrypto.isEncryptedPayload(blob) or len(blob) <= header_len + 16:
            raise ValueError("Invalid encrypted payload header")
        version = blob[len(MAGIC)]
        if version != VERSION:
            raise ValueError(f"Unsupported PKENC version: {version}")
        key = _b64d(dekB64)
        if len(key) != KEY_LEN:
            raise ValueError(f"DEK must decode to {KEY_LEN} bytes, got {len(key)}")
        nonce = bytes(blob[len(MAGIC) + 1 : header_len])
        ciphertext = bytes(blob[header_len:])
        try:
            return AESGCM(key).decrypt(nonce, ciphertext, aad if aad else None)
        except Exception as exc:
            raise ValueError("Decryption failed: invalid key or corrupted payload") from exc

    @staticmethod
    def encryptPickle(obj, dekB64: str, aad: bytes = b"") -> bytes:
        """Serialize ``obj`` and encrypt with AES-256-GCM in memory."""
        return PKDataCrypto.encryptBytes(
            pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL), dekB64, aad=aad
        )

    @staticmethod
    def decryptPickle(blob: bytes, dekB64: str, aad: bytes = b""):
        """Decrypt ``blob`` and unpickle strictly in memory (never writes plaintext to disk)."""
        return pickle.loads(PKDataCrypto.decryptBytes(blob, dekB64, aad=aad))

    @staticmethod
    def splitBaseAndDelta(stockDict: dict, latestDate: str = None):
        """Split ``{symbol: DataFrame}`` server-side into Base (< T) and Delta (>= T).

        Returns:
            tuple[dict, dict, str]: ``(base_dict, delta_dict, resolved_latest_date_ymd)``
        """
        import pandas as pd

        if not stockDict:
            return {}, {}, latestDate or ""

        if latestDate is None:
            max_dates = []
            for df in stockDict.values():
                if isinstance(df, pd.DataFrame) and not df.empty:
                    idx_dates = pd.to_datetime(df.index).strftime("%Y-%m-%d")
                    max_dates.append(idx_dates.max())
            latestDate = max(max_dates) if max_dates else ""

        if not latestDate:
            return dict(stockDict), {}, ""

        base_dict = {}
        delta_dict = {}
        for symbol, df in stockDict.items():
            if not isinstance(df, pd.DataFrame) or df.empty:
                base_dict[symbol] = df
                continue
            idx_dates = pd.to_datetime(df.index).strftime("%Y-%m-%d")
            base_df = df.loc[idx_dates < latestDate]
            delta_df = df.loc[idx_dates >= latestDate]
            if not base_df.empty:
                base_dict[symbol] = base_df
            if not delta_df.empty:
                delta_dict[symbol] = delta_df
        return base_dict, delta_dict, latestDate

    @staticmethod
    def mergeBaseAndDelta(baseDict: dict, deltaDict: dict) -> dict:
        """Merge Base (T-1) and Delta (T) ``{symbol: DataFrame}`` dicts in memory."""
        import pandas as pd

        if not deltaDict:
            return dict(baseDict or {})
        if not baseDict:
            return dict(deltaDict)

        merged = {}
        for symbol in baseDict.keys() | deltaDict.keys():
            b_df = baseDict.get(symbol)
            d_df = deltaDict.get(symbol)
            if isinstance(b_df, pd.DataFrame) and isinstance(d_df, pd.DataFrame):
                combined = pd.concat([b_df, d_df])
                combined = combined[~combined.index.duplicated(keep="last")].sort_index()
                merged[symbol] = combined
            elif d_df is not None:
                merged[symbol] = d_df
            else:
                merged[symbol] = b_df
        return merged