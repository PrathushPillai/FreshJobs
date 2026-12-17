"""Ask FreshJobs: a sentence into the Feed's filters (app/ask.py). The AI is faked: tests never call a real AI API."""
from fastapi.testclient import TestClient

from tests.conftest import sign_up

from app import ask
from app.main import app

ANSWER = {"q": "data engineer", "states": ["Massachusetts", "XX"], "cities": ["boston"], "remote_only": False,
          "sponsorship": "likely", "hide_no_sponsor": False, "everify_only": False, "cap_exempt_only": False,
          "show_consultancies": False, "exp_levels": ["entry", "junior"], "max_years": -1,
          "posted_within_hours": 20, "min_pay": 120000, "pay_stated": False, "sort": "keep",
          "summary": "Data engineer jobs in Boston, MA from likely sponsors"}


def test_clean_checks_every_value():
    out = ask.clean(ANSWER)
    f = out["filters"]
    assert out["q"] == "data engineer"
    assert f["states"] == ["MA"] and f["cities"] == ["Boston"]  # a state name became its code; "XX" dropped
    assert f["sponsor_likely"] == "likely" and f["hide_no_sponsor"] is True  # asking for sponsors hides "no sponsorship"
    assert f["exp_levels"] == ["entry"] and f["max_years"] is None  # "junior" isn't a level; -1 is "not set"
    assert f["posted_within_hours"] == 24  # snapped to the Feed's choices
    assert f["min_pay"] == 120000 and "sort" not in f  # "keep" leaves the sort alone
    assert f["hide_consultancies"] is True  # hidden unless the sentence asks for them
    assert ask.clean({**ANSWER, "show_consultancies": True})["filters"]["hide_consultancies"] is False
    bad = ask.clean({"min_pay": 99_999_999, "posted_within_hours": -5, "sort": "drop table", "sponsorship": "yes"})
    assert bad["filters"]["min_pay"] == 0 and bad["filters"]["posted_within_hours"] is None
    assert "sort" not in bad["filters"] and bad["filters"]["sponsor_likely"] == "any"


def test_ask_endpoint_uses_the_ai_and_counts_asks(session, monkeypatch):
    sent = []

    def fake_groq(messages, schema, name, max_tokens=0, http=None, effort=None):
        sent.append(messages)
        return dict(ANSWER), 300

    monkeypatch.setattr("app.resume_ats._groq", fake_groq)
    monkeypatch.setattr(ask.settings, "groq_api_key", "test-key")
    with TestClient(app) as c:
        sign_up(c)  # the first account is the admin: no daily limit
        r = c.post("/api/ask", json={"text": "data engineer jobs in Boston that sponsor, posted today, over $120K"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["q"] == "data engineer" and body["filters"]["cities"] == ["Boston"] and body["asks_left"] is None
        assert sent[0][-1]["content"].startswith("data engineer jobs in Boston")  # only the sentence goes out
        c.post("/api/auth/logout")
        sign_up(c, email="second@example.com")
        monkeypatch.setattr(ask, "ASKS_PER_DAY", 1)
        assert c.post("/api/ask", json={"text": "react jobs"}).json()["asks_left"] == 0
        assert c.post("/api/ask", json={"text": "react jobs"}).status_code == 429


def test_ask_without_an_ai_key_says_so(session, monkeypatch):
    monkeypatch.setattr(ask.settings, "groq_api_key", "")
    with TestClient(app) as c:
        sign_up(c)
        assert c.post("/api/ask", json={"text": "react jobs"}).status_code == 503
