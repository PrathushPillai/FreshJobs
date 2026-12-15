"""Web Push without a crypto library: an empty "wake up" push signed with VAPID (RFC 8292).

A push with no payload needs no message encryption (RFC 8291), only the VAPID JWT, signed with ES256 (ECDSA on
P-256 with SHA-256). The phone's service worker then asks /api/push/latest, with the user's login, what to show.
So this module is the P-256 arithmetic, key generation, the JWT, and the POST to the browser's push service.
The server has no `cryptography` package and installing one is a download, hence plain Python: signing takes a
few milliseconds, and a push goes out at most every few minutes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)

# NIST P-256 (secp256r1)
P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
A = P - 3
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
     0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2 and (y1 + y2) % P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1 + A) * pow(2 * y1, -1, P) % P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, P) % P
    x3 = (lam * lam - x1 - x2) % P
    return x3, (lam * (x1 - x3) - y1) % P


def _mul(k: int, point=G):
    result, addend = None, point
    while k:
        if k & 1:
            result = _add(result, addend)
        addend = _add(addend, addend)
        k >>= 1
    return result


def on_curve(point) -> bool:
    x, y = point
    return (y * y - (x * x * x + A * x + B)) % P == 0


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def public_bytes(d: int) -> bytes:
    """The uncompressed public point (0x04 | x | y), as a browser's applicationServerKey wants it."""
    x, y = _mul(d)
    return b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")


def sign(d: int, message: bytes) -> bytes:
    """ES256: the raw r | s signature (64 bytes) a JWT carries."""
    z = int.from_bytes(hashlib.sha256(message).digest(), "big")
    while True:
        k = secrets.randbelow(N - 1) + 1
        r = _mul(k)[0] % N
        if not r:
            continue
        s = pow(k, -1, N) * (z + r * d) % N
        if s:
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def verify(public: bytes, message: bytes, signature: bytes) -> bool:
    """Checks an ES256 signature (used by the tests; browsers' push services do the real check)."""
    q = (int.from_bytes(public[1:33], "big"), int.from_bytes(public[33:], "big"))
    r, s = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
    if not (0 < r < N and 0 < s < N) or not on_curve(q):
        return False
    z = int.from_bytes(hashlib.sha256(message).digest(), "big")
    w = pow(s, -1, N)
    point = _add(_mul(z * w % N), _mul(r * w % N, q))
    return point is not None and point[0] % N == r


def vapid_jwt(d: int, endpoint: str, subject: str, now: float | None = None) -> str:
    parts = urlsplit(endpoint)
    claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int((now or time.time()) + 12 * 3600), "sub": subject}
    signing_input = (b64url(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode()) + "."
                     + b64url(json.dumps(claims, separators=(",", ":")).encode()))
    return signing_input + "." + b64url(sign(d, signing_input.encode()))


def key_file() -> Path:
    from app.health import data_dir

    return data_dir() / "vapid.json"


_KEY: dict | None = None


def keys() -> dict:
    """The server's VAPID key pair ({"d": int, "public": base64url}), made once and kept in vapid.json next to
    the database (owner-only). A new key would end every phone's subscription, so it's never replaced."""
    global _KEY
    if _KEY is None:
        path = key_file()
        if path.exists():
            saved = json.loads(path.read_text())
            _KEY = {"d": int(saved["d"]), "public": saved["public"]}
        else:
            d = secrets.randbelow(N - 1) + 1
            _KEY = {"d": d, "public": b64url(public_bytes(d))}
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"d": str(d), "public": _KEY["public"]}))
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
    return _KEY


def send(endpoint: str, *, subject: str, client: httpx.Client | None = None, ttl: int = 3600) -> int:
    """POST an empty push to a subscription's endpoint; returns the HTTP status (201 = accepted; 404 or 410 =
    the subscription is gone; 0 = a network error)."""
    key = keys()
    headers = {"TTL": str(ttl), "Urgency": "high", "Content-Length": "0",
               "Authorization": f"vapid t={vapid_jwt(key['d'], endpoint, subject)}, k={key['public']}"}
    own = client is None
    client = client or httpx.Client(timeout=15)
    try:
        return client.post(endpoint, headers=headers, content=b"").status_code
    except httpx.HTTPError as e:
        log.warning("push to %s failed: %s", urlsplit(endpoint).netloc, type(e).__name__)
        return 0
    finally:
        if own:
            client.close()
