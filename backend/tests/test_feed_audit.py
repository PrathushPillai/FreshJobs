"""The nightly AI read of the newest feed jobs (pipeline/feed_audit) and its health check. Never calls a real AI."""
import json
from datetime import datetime, timedelta, timezone

from app import health
from app.config import settings
from app.models import Company, Job, ProbeCache
from app.pipeline import feed_audit

NIGHT = datetime(2026, 12, 21, 6, 0, tzinfo=timezone.utc)


class FakeResponse:
    def __init__(self, status, content=None):
        self.status_code, self._content, self.headers = status, content, {}

    def json(self):
        return {"choices": [{"message": {"content": json.dumps(self._content)}}]}


class FakeGroq:
    def __init__(self):
        self.calls = 0

    def post(self, url, json=None, timeout=None, headers=None):
        self.calls += 1
        lines = [line.split(". ", 1)[1] for line in json["messages"][1]["content"].splitlines()]
        return FakeResponse(200, {"items": [{"i": i, "not_it": "cook" in t.lower() or "electrical" in t.lower(),
                                             "not_us": "toronto" in t.lower()} for i, t in enumerate(lines)]})


def _add(session, rows):
    c = Company(name="Acme", ats="lever", slug="acme", enabled=True)
    session.add(c)
    session.flush()
    for n, (title, loc, us, role) in enumerate(rows):
        t = NIGHT - timedelta(minutes=n)
        session.add(Job(company_id=c.id, external_id=f"e{n}", title=title, url=f"https://x/{n}", company_name="Acme",
                        company_key="acme", location=loc, us_eligible=us, it_role=role, fingerprint=f"f{n}",
                        first_seen_at=t, last_seen_at=t, is_repost=False))
    session.commit()


def test_feed_audit_names_jobs_plainly_not_it_or_abroad_and_changes_nothing(session, monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "test-key")
    _add(session, [("Software Engineer", "Austin, TX", True, "tech"), ("Line Cook", "Austin, TX", True, "tech"),
                   ("Project Cook Manager", "Austin, TX", True, "edge"),
                   ("Data Engineer", "Toronto, ON", True, "tech"), ("Electrical Engineer", "Dallas, TX", True, "edge"),
                   ("Barista", "Austin, TX", True, "other"), ("Chef", "London", False, "edge")])
    fake = FakeGroq()
    out = feed_audit.step(session, NIGHT, http=fake, sleep=lambda s: None)
    # Hidden ("other") and non-US jobs aren't read; an electrical engineer is kept on purpose, never counted, and a
    # "could be IT" (edge) title isn't a wrong label either.
    assert out["read"] == 5 and out["flagged"] == 2 and out["not_it"] == 1 and out["not_us"] == 1
    assert {e["title"] for e in out["examples"]} == {"Line Cook", "Data Engineer"}
    assert session.query(Job).filter(Job.title == "Line Cook").one().it_role == "tech"  # nothing changed
    assert feed_audit.step(session, NIGHT, http=fake, sleep=lambda s: None) == "done today"
    check = health.check_feed_audit(session, NIGHT + timedelta(hours=1))
    assert check.level == "warn" and "Line Cook" in check.detail


def test_feed_audit_is_ok_when_little_is_flagged_and_warns_when_it_stops_running(session):
    session.add(ProbeCache(company_key=feed_audit.LAST, probed_at=NIGHT,
                           found=json.dumps({"read": 300, "flagged": 2, "not_it": 2, "not_us": 0, "examples": []})))
    session.commit()
    assert health.check_feed_audit(session, NIGHT + timedelta(hours=2)).level == "ok"
    assert health.check_feed_audit(session, NIGHT + timedelta(hours=60)).level == "warn"
