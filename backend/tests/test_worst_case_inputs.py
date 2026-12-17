"""Worst-case inputs on every API route: no request may answer 5xx or raise.

Walks every route of the app (included routers too) as the admin, an ordinary user and logged out, with path
ids that don't exist or aren't numbers, query parameters full of wrong types, huge numbers, 10,000-character
strings and FTS/SQL special characters, and JSON bodies with missing fields, wrong types and junk. A 4xx is
fine; a 5xx or an exception is a bug. The network is never reached: every httpx request answers 503 from
respx, the AI keys are blank (conftest), and background work that would start threads or processes is
switched off. Routes whose job is an outside service answer 502/503 by design when it's missing or refuses
(no Groq key, no push device); for those only a 500 or an exception counts."""
import os
import time
from datetime import timedelta

import httpx
import numpy as np
import pytest
import respx
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import BaseModel

from tests.conftest import sign_up

from app.main import app
from app.models import Company
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from app.sources import NormalizedJob

LONG = "x" * 10_000
# Values for query parameters (sent as text) and JSON fields (sent with their own type).
BAD = [None, "", LONG, -1, 0, 10**30, -(10**30), 1.5, "nan", True, [], ["a", "b"], {}, {"a": 1}, '"', "*",
       "NEAR(", "'", "%", "AND OR NOT", "😀🔥", "\x00", "a\"b*c'%;--", "NOT", "-", "^", "ü日本", "1e309", "0x10"]
# One field or parameter at a time gets a shorter list (the run stays near a minute).
BAD_EACH = [None, LONG, -1, 10**30, True, [], {"a": 1}, "\"*NEAR('%", "😀\x00", "1e309"]
QUERY_EACH = ['"', "NEAR(*", "'%", "AND OR NOT", "😀\x00", LONG, "-1", str(10**30), "nan", "1e309", ""]
QUERY_BAD = ['"', "*", "NEAR(", "'", "%", "AND OR NOT", "😀", LONG, "-1", "0", str(10**30), "nan", "", "x",
             "\x00", "a\"b*c'%;--", "^", "1e309"]
PATH_FEW = ["-1", str(10**30), "abc"]
PATH_BAD = ["0", "-1", "999999999", str(10**30), "abc", "😀日本", "%22%2A"]
# Routes that only talk to an outside service (Groq, a push service): 502/503 is their honest "not available".
OUTSIDE = {"/api/ask", "/api/jobs/{job_id}/tailor", "/api/resume/fix", "/api/jobs/{job_id}/outreach/drafts",
           "/api/push/test", "/api/apply/prepare"}
# Open bugs in files being edited elsewhere at the time of writing: (method, path, query parameter). admin.activity's
# user_id and before_id take any int, and a 30-digit one fails binding (OverflowError, 500); bound them with
# Query(None, ge=..., le=INT64_MAX) in app/admin.py and delete this entry.
KNOWN_OPEN: set[tuple[str, str, str]] = set()  # routes still failing a known way (none)
# Left out: logging out or swapping the session would end the run's login; Check now starts a poll.
SKIP = {("POST", "/api/auth/logout"), ("POST", "/api/admin/users/{user_id}/view-as"),
        ("POST", "/api/admin/view-as/stop"), ("POST", "/api/poll")}
# Path ids that exist, so body checks get past the 404.
VALID = {"job_id": "1", "app_id": "1"}


def _routes():
    def walk(routes, prefix=""):
        for r in routes:
            if hasattr(r, "original_router"):  # an included router
                ctx = r.include_context
                yield from walk(r.original_router.routes, prefix + (getattr(ctx, "prefix", "") or ""))
            elif isinstance(r, APIRoute):
                yield prefix + r.path, r
    out = []
    for path, r in walk(app.routes):
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            if (m, path) not in SKIP:
                out.append((m, path, r))
    return out


ROUTES = _routes()


def _fill(path, value):
    import re
    return re.sub(r"\{(\w+)\}", lambda m: value if value is not None else VALID.get(m.group(1), "999999999"), path)


def _query_names(dep) -> list[str]:
    names = [q.alias for q in dep.query_params]
    for sub in dep.dependencies:
        names += [n for n in _query_names(sub) if n not in names]
    return names


def _body_fields(route):
    fields = []
    for p in route.dependant.body_params:
        ann = p.field_info.annotation
        if isinstance(ann, type) and issubclass(ann, BaseModel):
            fields += list(ann.model_fields)
        else:
            fields.append(p.alias)
    return fields


def _bodies(route, path):
    fields = _body_fields(route)
    yield {}
    for bad in (None, [], "x", 12, [1, 2]):
        yield bad
    for v in BAD_EACH + ["", 1.5, "nan", "AND OR NOT", ["a", "b"], 0]:
        yield {f: v for f in fields}
    for f in fields:
        for v in BAD_EACH:
            yield {f: v}
    if path in ("/api/resume/structured", "/api/resume/docx"):
        for v in BAD:
            yield {"resume": {"name": v, "roles": [{"title": v, "bullets": [v, LONG]}, v], "skills": v,
                              "education": [v], "contact": {"email": v}, "projects": v}}
            yield {"resume": {"name": "A", "roles": v}, "format": v}
    if path == "/api/apply/answers":
        for v in BAD:
            yield {"answers": {"email": v, "sponsorship_future": v, "custom": v, LONG: v}}


FAILURES: list[str] = []
TIMES: dict = {}


def _check(resp, method, path, what):
    if isinstance(what, tuple) and len(what) == 3 and (method, path, what[1]) in KNOWN_OPEN:
        return
    allowed = (502, 503) if path in OUTSIDE else ()
    if isinstance(resp, Exception):
        FAILURES.append(f"{method} {path} {what!r:.300} raised {type(resp).__name__}: {str(resp)[:300]}")
    elif not (resp.status_code < 500 or resp.status_code in allowed):
        FAILURES.append(f"{method} {path} {what!r:.300} -> {resp.status_code}: {resp.text[:300]}")


@pytest.fixture()
def clients(session, now, monkeypatch):
    from app import apply_queue, employer_signals, main, matching
    from app.pipeline import scoring

    # No processes, model downloads or background threads on the shared in-memory database.
    monkeypatch.setattr(scoring, "refresh_in_background", lambda *a, **k: None)
    monkeypatch.setattr(matching, "embed", lambda texts: np.ones((len(texts), 384), dtype=np.float32) / 384 ** 0.5)
    monkeypatch.setattr(apply_queue, "_prepare_all", lambda *a, **k: None)
    monkeypatch.setattr(employer_signals, "_rebuild_in_background", lambda *a, **k: None)
    monkeypatch.setattr(main, "refresh_role_match", lambda *a, **k: None)
    from app.pipeline import poller
    monkeypatch.setattr(poller, "refresh_role_match", lambda *a, **k: None)
    monkeypatch.setattr(main, "_refresh_suggestions", lambda *a, **k: None)
    monkeypatch.setattr(main, "_recount_open_jobs", lambda *a, **k: None)

    acme = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(acme)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, acme, [], prefs, now - timedelta(hours=1))
    process_company(session, acme, [
        NormalizedJob(external_id=str(i), title=t, url=f"https://x/{i}", locations=[loc],
                      description="Requires 3+ years of Python and SQL. " * 5)
        for i, (t, loc) in enumerate([("Data Analyst", "Austin, TX"), ("Software Engineer", "Remote"),
                                      ("Data Engineer", "Seattle, WA")], start=1)], prefs, now)
    session.commit()
    with respx.mock(assert_all_called=False) as net:
        net.route().mock(return_value=httpx.Response(503))
        with TestClient(app, raise_server_exceptions=True) as admin:
            sign_up(admin)
            r = admin.post("/api/applications", json={"job_id": 1, "status": "saved"})
            assert r.status_code < 300, r.text
            user = TestClient(app, raise_server_exceptions=True)
            sign_up(user, email="user@example.test", name="User")
            anon = TestClient(app, raise_server_exceptions=True)
            yield {"admin": admin, "user": user, "anon": anon}


def _send(c, method, url, *, params=None, body=..., headers=None):
    kw = {"params": params, "headers": headers}
    if body is not ...:
        kw["json"] = body
    try:
        return c.request(method, url, **kw)
    except Exception as e:  # noqa: BLE001 - an exception from the app is a finding, recorded with the input
        return e


def test_every_route_survives_worst_case_inputs(clients):
    FAILURES.clear()
    assert len(ROUTES) > 90  # included routers are walked too
    # The extension's routes take a key, not the cookie: give each logged-in client one so they get past it.
    keys = {who: clients[who].post("/api/apply/extension", json={"label": "t"}).json()["key"] for who in ("user", "admin")}
    user_refused = set()  # routes the ordinary user gets 403 on: the admin gets the full run there
    for who in ("user", "admin", "anon"):
        c = clients[who]
        for method, path, route in ROUTES:
            t0 = time.perf_counter()
            has_body = bool(route.dependant.body_params)
            plain_body = {} if has_body else ...
            ext = {"Authorization": f"Bearer {keys[who]}"} if path.startswith("/api/ext/") and who in keys else None

            def send(url, **kw):
                kw.setdefault("headers", ext)
                kw.setdefault("body", plain_body)
                return _send(c, method, url, **kw)

            # Ids that don't exist or aren't numbers (every kind for the user and admin-only routes).
            if "{" in path:
                for pv in (PATH_BAD if who == "user" or (method, path) in user_refused else PATH_FEW):
                    url = _fill(path, pv)
                    _check(send(url), method, path, (who, url))
            url = _fill(path, None)
            first = send(url)
            _check(first, method, path, (who, "plain"))
            if who == "anon":
                continue
            if who == "user" and getattr(first, "status_code", None) == 403:
                user_refused.add((method, path))
            full = who == "user" or (method, path) in user_refused
            # Query parameters: all at once with each bad value, and (full run) each alone with each.
            qnames = _query_names(route.dependant)
            if qnames:
                for v in (QUERY_BAD if full else QUERY_EACH):
                    if v is LONG:
                        continue  # 10,000 characters times every parameter is more than a URL holds
                    params = [(n, v) for n in qnames] * 2  # repeated too
                    _check(send(url, params=params), method, path, (who, "all", v))
                if full:
                    for n in qnames:
                        for v in QUERY_EACH:
                            _check(send(url, params={n: v}), method, path, (who, n, v))
            if has_body:
                for b in (_bodies(route, path) if full else [{}, None, "x"]):
                    _check(send(url, body=b), method, path, (who, b))
                try:
                    r = c.request(method, url, content=b"{not json",
                                  headers={"content-type": "application/json", **(ext or {})})
                except Exception as e:  # noqa: BLE001
                    r = e
                _check(r, method, path, (who, "bad json"))
            if path.startswith("/api/ext/") and full:
                for h in ("Bearer ", "Bearer " + LONG, "Bearer '\"*%", "Basic abc", "fjx_"):
                    _check(send(url, headers={"Authorization": h}), method, path, (who, h))
            TIMES[(who, method, path)] = time.perf_counter() - t0  # the slowest routes, in WORST_CASE_OUT
        if who != "anon":
            me = c.get("/api/auth/me")
            assert me.status_code == 200 and me.json().get("email"), f"{who} was logged out during the run"
    if os.environ.get("WORST_CASE_OUT"):  # the full list, for fixing
        with open(os.environ["WORST_CASE_OUT"], "w", encoding="utf-8") as f:
            f.write("\n".join(dict.fromkeys(FAILURES)))
            f.write("\n\n" + "\n".join(f"{t:.2f} {k}" for k, t in sorted(TIMES.items(), key=lambda x: -x[1])[:25]))
    assert not FAILURES, f"{len(FAILURES)} failures:\n" + "\n".join(dict.fromkeys(FAILURES))
