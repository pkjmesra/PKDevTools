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
A signed statement of what a user has paid for, carried inside the user's OTP-protected PDF.

Why a signature and not "encrypted details plus the key": whoever can read the key can also write
the data, and the console app is open source, so a key shipped to it protects nothing. An Ed25519
signature is different: the PRIVATE key stays with the job that builds the PDFs (``PK_PLAN_SIGNING_KEY``,
a CI secret) and the console only carries the PUBLIC key (``PK_PLAN_PUBLIC_KEY`` or ``PUBLIC_KEY_B64``),
which can verify but never create a claim. The PDF's own password (the OTP) is what keeps the claim
private to its owner. A claim is bound to one userid and has an expiry date.

Claim token: ``base64url(json) + "." + base64url(signature)``. No signing key configured -> no claim
is issued; no public key configured -> verification is skipped (legacy behaviour). One-time setup:
``python -m PKDevTools.classes.PlanClaim keygen``.
"""
import base64
import json
import os

PUBLIC_KEY_B64 = "P8fCb98YXqybk_BDytineL8-1by-oOXnovd-Zn8UOcE"  # paste the output of `keygen` (public line) here, or set PK_PLAN_PUBLIC_KEY

OK = "OK"
MISSING = "MISSING"
BAD_SIGNATURE = "BAD_SIGNATURE"
WRONG_USER = "WRONG_USER"
EXPIRED = "EXPIRED"


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def publicKey() -> str:
    return (os.environ.get("PK_PLAN_PUBLIC_KEY") or PUBLIC_KEY_B64 or "").strip()


def signingKey() -> str:
    key = (os.environ.get("PK_PLAN_SIGNING_KEY") or "").strip()
    if key:
        return key
    try:
        from PKDevTools.classes.Environment import PKEnvironment
        return str(PKEnvironment().allSecrets.get("PK_PLAN_SIGNING_KEY") or "").strip()
    except Exception:
        return ""


def generateKeyPair():
    """(private, public) as base64url strings (32 raw bytes each)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    raw = serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    private = key.private_bytes(*raw)
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return _b64e(private), _b64e(public)


def issue(userid, model, validUntil, scans=(), plan="", privateKey=None):
    """Signed token, or None when no signing key is configured (callers then create a legacy PDF)."""
    privateKey = privateKey or signingKey()
    if not privateKey:
        return None
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    claim = {"u": str(userid), "m": int(model), "p": str(plan), "v": str(validUntil), "s": sorted(set(scans))}
    body = json.dumps(claim, separators=(",", ":"), sort_keys=True).encode()
    signature = Ed25519PrivateKey.from_private_bytes(_b64d(privateKey)).sign(body)
    return f"{_b64e(body)}.{_b64e(signature)}"


def verify(token, userid, today=None, publicKeyB64=None):
    """
    (status, claim). status is OK, MISSING, BAD_SIGNATURE, WRONG_USER or EXPIRED; ``claim`` is the
    decoded dict only when OK. ``today`` is a 'YYYY-MM-DD' string (default: now, India time).
    """
    if not token:
        return MISSING, None
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        body, signature = str(token).split(".", 1)
        Ed25519PublicKey.from_public_bytes(_b64d(publicKeyB64 or publicKey())).verify(_b64d(signature), _b64d(body))
        claim = json.loads(_b64d(body))
    except Exception:
        return BAD_SIGNATURE, None
    if str(claim.get("u")) != str(userid):
        return WRONG_USER, None
    if today is None:
        from PKDevTools.classes.PKDateUtilities import PKDateUtilities
        today = PKDateUtilities.YmdStringFromDate()
    if str(claim.get("v", "")) < str(today):  # ISO dates compare as text
        return EXPIRED, None
    return OK, claim


if __name__ == "__main__":  # pragma: no cover
    import sys
    if sys.argv[1:] == ["keygen"]:
        private, public = generateKeyPair()
        print(f"PRIVATE (CI secret PK_PLAN_SIGNING_KEY, never commit): {private}")
        print(f"PUBLIC  (PUBLIC_KEY_B64 / PK_PLAN_PUBLIC_KEY)        : {public}")
    else:
        print("usage: python -m PKDevTools.classes.PlanClaim keygen")
