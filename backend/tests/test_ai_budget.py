"""Groq's free quota shared between people's AI features and background jobs (app/ai_budget.py)."""

from datetime import datetime, timedelta, timezone

import pytest

from app import ai_budget

NOW = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
M = "openai/gpt-oss-20b"


class Resp:
    def __init__(self, remaining=None, limit=100, status=200, text=""):
        self.status_code, self.text = status, text
        self.headers = {} if remaining is None else {"x-ratelimit-remaining-requests": str(remaining),
                                                     "x-ratelimit-limit-requests": str(limit),
                                                     "x-ratelimit-reset-requests": "23h31m12s"}


@pytest.fixture(autouse=True)
def fresh_ledger():
    ai_budget._memory.clear()
    yield
    ai_budget._memory.clear()


def test_groq_reset_times_parse():
    assert ai_budget.duration("23h31m12s") == 23 * 3600 + 31 * 60 + 12
    assert ai_budget.duration("697ms") == pytest.approx(0.697)
    assert ai_budget.duration("") is None


def test_background_jobs_stop_at_the_reserve_and_resume_as_it_refills():
    assert ai_budget.background_ok(M, now=NOW)  # never seen: go ahead, Groq's answer will tell
    ai_budget.note(M, Resp(remaining=41), "staffing_review", now=NOW)
    assert ai_budget.remaining(M, now=NOW) == 41 and ai_budget.reserve(M) == 40
    assert ai_budget.background_ok(M, now=NOW)
    ai_budget.note(M, Resp(remaining=40), "staffing_review", now=NOW)
    assert not ai_budget.background_ok(M, now=NOW)  # the last 40 are people's
    # about one request refills every 14.4 minutes
    assert ai_budget.remaining(M, now=NOW + timedelta(minutes=15)) == 41
    assert ai_budget.background_ok(M, now=NOW + timedelta(minutes=15))
    assert ai_budget.remaining(M, now=NOW + timedelta(days=2)) == 100


def test_a_response_without_headers_is_counted_and_usage_is_kept_per_kind():
    ai_budget.note(M, Resp(remaining=50), "ask", now=NOW)
    ai_budget.note(M, Resp(), "ask", now=NOW)
    ai_budget.note(M, Resp(status=429, text="Rate limit reached on tokens per minute (TPM)"), "tailor", now=NOW)
    st = ai_budget.status(now=NOW)[M]
    assert st["left"] == 48 and st["today"] == {"ask": 2, "tailor": 1}


def test_a_daily_429_marks_the_model_empty():
    ai_budget.note(M, Resp(status=429, text="Rate limit reached for model on requests per day (RPD): Limit 100"),
                   "visa_reader", now=NOW)
    assert ai_budget.remaining(M, now=NOW) == 0 and not ai_budget.background_ok(M, now=NOW)


def test_people_go_to_the_model_with_requests_left(monkeypatch):
    from app import resume_ats

    ai_budget.note("openai/gpt-oss-20b", Resp(remaining=0), "ask")
    ai_budget.note("openai/gpt-oss-120b", Resp(remaining=60), "visa_reader")
    asked = []

    class Http:
        def post(self, url, json, headers):
            asked.append(json["model"])
            r = Resp(remaining=59)
            r.json = lambda: {"choices": [{"message": {"content": "{\"a\": 1}"}, "finish_reason": "stop"}],
                              "usage": {"total_tokens": 10}}
            r.raise_for_status = lambda: None
            return r

    out, _ = resume_ats._groq([{"role": "user", "content": "x"}], {}, "ask", http=Http())
    assert out == {"a": 1} and asked == ["openai/gpt-oss-120b"]


def test_background_callers_leave_the_reserve_alone(session):
    from app.pipeline import ai_titles, staffing_review

    ai_budget.note(ai_titles.MODEL, Resp(remaining=40), "ask")
    calls = []

    class Http:
        def post(self, *a, **k):
            calls.append(1)
            raise AssertionError("no request should be sent")

    assert ai_titles._call(["Data Engineer"], "p", {}, http=Http()) is None
    assert staffing_review.ask("Acme", ["Data Engineer"], ["text"], http=Http()) is None
    assert calls == []


def test_health_warns_when_even_the_best_model_is_nearly_out(monkeypatch):
    from app import health
    from app.config import settings

    monkeypatch.setattr(settings, "groq_api_key", "test")
    ai_budget.note("openai/gpt-oss-20b", Resp(remaining=3), "ask", now=NOW)
    ai_budget.note("openai/gpt-oss-120b", Resp(remaining=2), "visa_reader", now=NOW)
    c = health.check_ai_quota(NOW)
    assert c.level == "warn" and "nearly out" in c.detail and "gpt-oss-20b 3/100" in c.detail
    ai_budget.note("openai/gpt-oss-120b", Resp(remaining=60), "visa_reader", now=NOW)
    assert health.check_ai_quota(NOW).level == "ok"
