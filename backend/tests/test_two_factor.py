"""The second login step: an authenticator-app code after the password (app/totp.py, app/auth.py)."""

import base64

from fastapi.testclient import TestClient

from app import totp
from app.main import app
from app.models import User
from tests.conftest import sign_up
from tests.test_accounts import link_token, mail  # noqa: F401  (the mail fixture)

PW = "correct horse battery"


def test_codes_match_the_rfc_6238_test_vectors():
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert totp.code_at(secret, 59 // 30) == "287082"
    assert totp.code_at(secret, 1111111109 // 30) == "081804"
    assert totp.match(secret, "287 082", now=59) == 1
    assert totp.match(secret, "287082", now=59, after=1) is None  # used once, never again
    assert totp.match(secret, "000000", now=59) is None


def _turn_on(c, session):
    r = c.post("/api/auth/2fa/setup", json={"password": "wrong"})
    assert r.status_code == 400
    r = c.post("/api/auth/2fa/setup", json={"password": PW})
    assert r.status_code == 200 and r.json()["uri"].startswith("otpauth://totp/FreshJobs:")
    secret = r.json()["secret"]
    assert c.post("/api/auth/2fa/enable", json={"code": "123456"}).status_code in (400,)  # a wrong code
    r = c.post("/api/auth/2fa/enable", json={"code": totp.code_at(secret, totp.now_counter())})
    assert r.status_code == 200
    codes = r.json()["recovery_codes"]
    assert len(codes) == 8
    return secret, codes


def test_login_needs_the_code_once_it_is_on_and_recovery_codes_work_once(session):
    with TestClient(app) as c, TestClient(app) as other:
        sign_up(c, "me@example.test", PW)
        other.post("/api/auth/login", json={"email": "me@example.test", "password": PW})
        secret, codes = _turn_on(c, session)
        assert c.get("/api/auth/me").json()["two_factor"] is True
        assert other.get("/api/prefs").status_code == 401  # other browsers log in again, with the code
        assert c.get("/api/prefs").status_code == 200

        login = {"email": "me@example.test", "password": PW}
        r = other.post("/api/auth/login", json=login)
        assert r.status_code == 401 and r.json()["detail"] == "two_factor_required"
        assert other.get("/api/prefs").status_code == 401
        # The code used to turn it on can't be used again; a wrong one is refused
        assert other.post("/api/auth/login", json=dict(login, code="000000")).status_code == 401
        assert other.post("/api/auth/login", json=dict(login, code=codes[0])).status_code == 200
        assert other.get("/api/prefs").status_code == 200
        other.post("/api/auth/logout")
        assert other.post("/api/auth/login", json=dict(login, code=codes[0])).status_code == 401  # used up
        assert c.get("/api/auth/2fa").json() == {"enabled": True, "recovery_left": 7}
        # A wrong password never reaches the code question
        r = other.post("/api/auth/login", json={"email": "me@example.test", "password": "nope nope"})
        assert r.status_code == 401 and r.json()["detail"] != "two_factor_required"

        # Turning it off needs the password and a code (the failures above count against this address: reset)
        from app import auth
        auth._failures.clear()
        assert c.post("/api/auth/2fa/disable", json={"password": PW, "code": "000000"}).status_code == 400
        assert c.post("/api/auth/2fa/disable", json={"password": PW, "code": codes[1]}).status_code == 200
        assert other.post("/api/auth/login", json=login).status_code == 200


def test_a_reset_link_alone_does_not_get_past_the_code(session, mail):  # noqa: F811
    with TestClient(app) as c:
        sign_up(c, "me@example.test", PW)
        secret, codes = _turn_on(c, session)
        c.post("/api/auth/logout")
        c.post("/api/auth/forgot", json={"email": "me@example.test"})
        token = link_token([m for m in mail if m[0] == "reset"][0][2])
        r = c.post("/api/auth/reset", json={"token": token, "password": "new password 2"})
        assert r.status_code == 401 and r.json()["detail"] == "two_factor_required"
        assert c.get("/api/prefs").status_code == 401
        r = c.post("/api/auth/reset", json={"token": token, "password": "new password 2", "code": codes[2]})
        assert r.status_code == 200 and c.get("/api/prefs").status_code == 200  # the link still worked


def test_the_server_can_turn_it_off_for_a_locked_out_account(session, monkeypatch):
    import scripts.disable_2fa as d

    with TestClient(app) as c:
        sign_up(c, "me@example.test", PW)
        _turn_on(c, session)
    monkeypatch.setattr(d, "SessionLocal", lambda: session)
    monkeypatch.setattr(session, "close", lambda: None)
    assert d.main("ME@example.test") == 0
    session.expire_all()
    u = session.query(User).filter_by(email="me@example.test").one()
    assert not u.totp_enabled and u.totp_secret is None
