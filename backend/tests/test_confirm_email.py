"""A new account confirms its email before it can use the portal (a made-up "sid@gmail.com" signed up on
2026-12-20 and the welcome email bounced), it can fix a wrong address, and sign-ups to domains that take no mail
are refused."""

import pytest
from fastapi.testclient import TestClient

from app import auth
from app.main import app
from tests.conftest import sign_up


@pytest.fixture()
def mail_on(monkeypatch):
    """Email really goes out (the gate is only on then); welcome emails are captured, never sent."""
    from app.notify import email

    box = []
    monkeypatch.setattr(email, "email_mode", lambda: "on")
    monkeypatch.setattr(email, "send_welcome", lambda user, link: box.append((user.email, link)) or True)
    return box


def _confirm(c, link):
    return c.post("/api/auth/verify", json={"token": link.split("verify=", 1)[1]})


def test_an_unconfirmed_account_sees_only_the_confirm_screen_until_it_confirms(session, mail_on):
    with TestClient(app) as admin_c, TestClient(app) as c:
        sign_up(admin_c, "admin@example.test")  # the first account is the admin: never held back
        assert admin_c.get("/api/auth/me").json()["confirm_required"] is False
        assert admin_c.get("/api/jobs").status_code == 200

        me = sign_up(c, "sid@example.test", name="Sid")
        assert me["confirm_required"] is True
        r = c.get("/api/jobs")
        assert r.status_code == 403 and r.json()["detail"] == auth.EMAIL_NOT_CONFIRMED
        assert c.get("/api/profile").status_code == 403
        assert c.get("/api/auth/me").status_code == 200  # the page still knows who it is
        assert c.post("/api/auth/resend-verification").status_code == 200

        assert _confirm(c, mail_on[-1][1]).status_code == 200
        assert c.get("/api/auth/me").json()["confirm_required"] is False
        assert c.get("/api/jobs").status_code == 200


def test_a_wrong_address_can_be_fixed_and_the_new_link_goes_there(session, mail_on):
    with TestClient(app) as admin_c, TestClient(app) as c:
        sign_up(admin_c, "admin@example.test")
        sign_up(c, "sid@example.test", name="Sid")
        old_link = mail_on[-1][1]
        taken = c.post("/api/auth/change-email", json={"email": "admin@example.test"})
        assert taken.status_code == 409
        r = c.post("/api/auth/change-email", json={"email": "Sid.Real@Example.test"})
        assert r.status_code == 200 and r.json()["email"] == "sid.real@example.test" and r.json()["sent"]
        assert mail_on[-1][0] == "sid.real@example.test"
        assert _confirm(c, old_link).status_code == 400  # the link sent to the wrong address no longer works
        assert _confirm(c, mail_on[-1][1]).status_code == 200
        assert c.get("/api/jobs").status_code == 200
        assert c.post("/api/auth/change-email", json={"email": "x@example.test"}).status_code == 400  # confirmed now


def test_without_real_email_nobody_is_held_back(session):
    """A test or unset mail server could never deliver the link (tests, the laptop copy)."""
    with TestClient(app) as admin_c, TestClient(app) as c:
        sign_up(admin_c, "admin@example.test")
        assert sign_up(c, "sid@example.test")["confirm_required"] is False
        assert c.get("/api/jobs").status_code == 200


def test_sign_up_to_a_mail_domain_that_does_not_exist_is_refused(session, monkeypatch):
    monkeypatch.setattr(auth, "_nameservers", lambda: ["192.0.2.1"])
    answers = {("gmial.con", 15): (3, 0), ("gmail.com", 15): (0, 5), ("nomx.test", 15): (0, 0),
               ("nomx.test", 1): (0, 0), ("webonly.test", 15): (0, 0), ("webonly.test", 1): (0, 1)}
    monkeypatch.setattr(auth, "_dns_query", lambda name, qtype, server: answers.get((name, qtype)))
    assert auth.domain_takes_mail("a@gmial.con") is False
    assert auth.domain_takes_mail("a@nomx.test") is False
    assert auth.domain_takes_mail("a@gmail.com") is True
    assert auth.domain_takes_mail("a@webonly.test") is True  # no MX but an address: mail goes there
    assert auth.domain_takes_mail("a@unknown.test") is True  # no answer: never turn a real person away
    with TestClient(app) as c:
        r = c.post("/api/auth/signup", json={"name": "Sid", "email": "sid@gmial.con", "password": "correct horse battery"})
        assert r.status_code == 400 and "can't receive mail" in r.json()["detail"]


def test_links_are_never_written_to_the_log_once_email_really_goes_out(session, monkeypatch, caplog):
    """Without a mail server the link is logged so the laptop copy can be confirmed; with one, a failed send
    must not leave a working link in the server's log."""
    from app.notify import email

    monkeypatch.setattr(email, "send_welcome", lambda user, link: False)  # the send fails
    monkeypatch.setattr(email, "email_mode", lambda: "on")
    with TestClient(app) as admin_c, TestClient(app) as c:
        sign_up(admin_c, "admin@example.test")
        with caplog.at_level("INFO"):
            sign_up(c, "sid@example.test")
            c.post("/api/auth/resend-verification")
        assert "verify=" not in caplog.text and "could not be sent" in caplog.text
    monkeypatch.setattr(email, "email_mode", lambda: "off")
    caplog.clear()
    with TestClient(app) as c2, caplog.at_level("INFO"):
        sign_up(c2, "laptop@example.test")
        assert "verify=" in caplog.text
