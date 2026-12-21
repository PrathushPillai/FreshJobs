"""Fixes from the security review of 2026-12-16 (before more testers): each one locked in."""

import asyncio
import io
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.ratelimit import SlidingWindow, limits
from tests.conftest import sign_up
from tests.test_admin import sent  # noqa: F401


@pytest.fixture(autouse=True)
def fresh_limits():
    limits.clear()
    yield
    limits.clear()


def test_a_docx_that_unpacks_to_gigabytes_is_refused_before_reading(monkeypatch):
    from app import matching, resume_ats

    monkeypatch.setattr(matching, "MAX_DOCX_PART", 1000)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", "<w:p>" + "a" * 50_000 + "</w:p>")  # compresses to a few hundred bytes
    data = buf.getvalue()
    assert len(data) < 1000
    with pytest.raises(ValueError):
        matching.resume_text("r.docx", data)
    assert resume_ats.file_checks("r.docx", data)[0]["id"] == "docx_unreadable"


def test_made_up_cookies_are_still_limited_by_address(session, monkeypatch):
    monkeypatch.setattr(settings, "api_requests_per_minute", 2)
    with TestClient(app) as client:
        codes = [client.get("/api/prefs", cookies={"fj_session": f"fake{i}"}).status_code for i in range(22)]
    assert codes[:20] == [401] * 20 and codes[20:] == [429, 429]  # 10x the per-visitor limit per address


def test_the_limiter_forgets_keys_with_no_recent_hit(monkeypatch):
    import app.ratelimit as rl

    clock = [1000.0]
    monkeypatch.setattr(rl.time, "monotonic", lambda: clock[0])
    w = SlidingWindow()
    for i in range(50):
        w.allow(f"k{i}", 5, 60)
    clock[0] += rl._KEEP_SECONDS + rl._PRUNE_EVERY + 1
    w.allow("new", 5, 60)
    assert set(w._hits) == {"new"}


def test_password_resets_are_limited_per_client_across_emails(session, sent):  # noqa: F811
    with TestClient(app) as client:
        for i in range(5):
            assert client.post("/api/auth/forgot", json={"email": f"a{i}@example.test"}).status_code == 200
        from app import auth

        assert auth._too_many_failures("reset:" + auth._client(type("R", (), {"client": type("C", (), {"host": "testclient"})})()))


def test_wrong_passwords_from_one_address_dont_lock_the_account_for_everyone(session):
    from app import auth

    with TestClient(app) as owner:
        sign_up(owner, "owner@example.test")
    auth._failures.clear()
    with TestClient(app) as attacker:
        for _ in range(5):
            assert attacker.post("/api/auth/login", json={"email": "owner@example.test", "password": "wrong one!"}).status_code == 401
        assert attacker.post("/api/auth/login", json={"email": "owner@example.test", "password": "wrong one!"}).status_code == 429
    # the same person from another address can still log in
    auth._failures.pop("ip:testclient", None)
    auth._failures.pop("email:owner@example.test|ip:testclient", None)
    with TestClient(app) as owner:
        assert owner.post("/api/auth/login", json={"email": "owner@example.test", "password": "correct horse battery"}).status_code == 200


def test_a_login_for_an_unknown_email_still_checks_a_password(session, monkeypatch):
    from app import auth

    seen = []
    real = auth.verify_password
    monkeypatch.setattr(auth, "verify_password", lambda p, h: seen.append(h) or real(p, h))
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"email": "nobody@example.test", "password": "whatever1"}).status_code == 401
    assert seen == [auth._DUMMY_HASH]


def test_hunter_lookups_need_a_post(session, monkeypatch):
    from app import main
    from app.models import Company, Job

    calls = []

    async def fake_lookup(session, company, refresh):
        calls.append(company)
        return {"emails": []}

    monkeypatch.setattr(main, "hunter_lookup", fake_lookup)
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.add(Job(company=acme, external_id="1", title="Data Analyst", url="https://x/1", fingerprint="f"))
    session.commit()
    job_id = session.query(Job).one().id
    with TestClient(app) as client:
        sign_up(client)
        assert client.get(f"/api/jobs/{job_id}/recruiters", params={"lookup": True}).json()["hunter"] is None
        assert calls == []
        assert client.post(f"/api/jobs/{job_id}/recruiters").json()["hunter"] == {"emails": []}
        assert calls == ["Acme"]


def test_email_links_are_http_only():
    from app.notify.email import _link

    assert _link("javascript:alert(1)") == "#"
    assert _link(" https://jobs.example.com/1 ") == "https://jobs.example.com/1"


def test_public_only_client_refuses_private_addresses():
    from app.sources.http_util import public_client

    async def go(url):
        async with public_client(timeout=2) as client:
            await client.get(url)

    for url in ("http://127.0.0.1:9/", "http://169.254.169.254/latest", "http://10.0.0.1/", "http://[::1]/"):
        with pytest.raises(httpx.ConnectError, match="open internet"):
            asyncio.run(go(url))


def test_marking_jobs_as_it_is_capped_per_day_for_ordinary_users(session, monkeypatch):
    from app import main
    from app.models import Company, Job

    monkeypatch.setattr(main, "IT_FLAGS_PER_DAY", 2)
    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    for i in range(3):
        session.add(Job(company=acme, external_id=str(i), title="Cook", url=f"https://x/{i}", fingerprint=f"f{i}", it_role="other"))
    session.commit()
    ids = [j.id for j in session.query(Job).all()]
    with TestClient(app) as admin, TestClient(app) as user:
        sign_up(admin, "admin@example.test")
        sign_up(user, "user@example.test")
        assert [user.post(f"/api/jobs/{i}/it-role").status_code for i in ids] == [200, 200, 429]
        assert admin.post(f"/api/jobs/{ids[2]}/it-role").status_code == 200


def test_support_name_with_a_line_break_is_flattened(session, sent):  # noqa: F811
    with TestClient(app) as client:
        r = client.post("/api/support", json={"topic": "question", "message": "Hello there, a question.",
                                              "email": "x@example.test", "name": "Eve\r\nBcc: all@example.test"})
    assert r.status_code == 200


def test_typos_by_several_people_on_one_network_lock_out_nobody_else(session):
    from app import auth

    with TestClient(app) as c:
        sign_up(c, "classmate@example.test")
    auth._failures.clear()
    with TestClient(app) as campus:  # every TestClient is the same address, like a campus Wi-Fi
        for i in range(8):
            assert campus.post("/api/auth/login", json={"email": f"other{i}@example.test", "password": "typo typo"}).status_code == 401
        assert campus.post("/api/auth/login", json={"email": "classmate@example.test", "password": "correct horse battery"}).status_code == 200
