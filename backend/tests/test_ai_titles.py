"""The nightly AI second opinion on titles the rules hide (pipeline/ai_titles). Never calls a real AI API."""

import json
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.models import Company, Job, ProbeCache
from app.pipeline import ai_titles

NIGHT = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)


class FakeResponse:
    def __init__(self, status, content=None):
        self.status_code = status
        self._content = content

    def json(self):
        return {"choices": [{"message": {"content": json.dumps(self._content)}}]}


class FakeGroq:
    """Answers "it" for titles containing any of `it_words`; records the titles asked."""

    def __init__(self, it_words=(), status=200):
        self.it_words, self.status, self.asked = it_words, status, []

    def post(self, url, json=None, timeout=None, headers=None):
        lines = json["messages"][1]["content"].splitlines()
        titles = [line.split(". ", 1)[1] for line in lines]
        self.asked += titles
        if self.status != 200:
            return FakeResponse(self.status)
        return FakeResponse(200, {"items": [{"i": i, "it": any(w in t.lower() for w in self.it_words)}
                                            for i, t in enumerate(titles)]})


def _jobs(session, titles, *, found=NIGHT - timedelta(hours=3), role="other"):
    c = Company(name="Acme", ats="lever", slug="acme", enabled=True)
    session.add(c)
    session.flush()
    out = []
    for n, t in enumerate(titles):
        j = Job(company_id=c.id, external_id=f"x{n}-{t}", title=t, url=f"https://x/{n}", company_name="Acme",
                company_key="acme", location="Austin, TX", us_eligible=True, it_role=role, fingerprint=f"f{n}{t}",
                first_seen_at=found, last_seen_at=found, is_repost=False)
        session.add(j)
        out.append(j)
    session.commit()
    return out


def test_step_keeps_titles_the_ai_calls_it_and_remembers_every_answer(session, monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "test-key")
    ai_titles._reset_cache()
    jobs = _jobs(session, ["Workday Analyst II", "Workday Analyst II", "Pantry Analyst", "Line Cook",
                           "Security Officer"])
    fake = FakeGroq(it_words=("workday",))
    out = ai_titles.step(session, NIGHT, http=fake, sleep=lambda s: None)
    # Line Cook has no IT-looking word, and a rule names Security Officer as not IT: neither is asked.
    assert sorted(fake.asked) == ["Pantry Analyst", "Workday Analyst II"]
    assert out == {"candidates": 2, "asked": 2, "called_it": 1, "jobs_kept": 2}
    session.expire_all()
    roles = {j.id: session.get(Job, j.id).it_role for j in jobs}
    assert [roles[j.id] for j in jobs] == ["edge", "edge", "other", "other", "other"]
    assert session.get(ProbeCache, "ait:workday analyst ii").found == "it"
    assert session.get(ProbeCache, "ait:pantry analyst").found == "no"
    # once a night: a second call the same night asks nothing
    assert ai_titles.step(session, NIGHT + timedelta(hours=1), http=fake) == "done today"
    # and a later job with that title is kept as it's saved
    assert ai_titles.rescued(session, "  Workday  Analyst II ")
    assert not ai_titles.rescued(session, "Pantry Analyst")


def test_step_waits_for_the_night_and_a_key_and_stops_on_errors(session, monkeypatch):
    ai_titles._reset_cache()
    _jobs(session, ["Workday Analyst II"])
    fake = FakeGroq(it_words=("workday",))
    monkeypatch.setattr(settings, "groq_api_key", "")
    assert ai_titles.step(session, NIGHT, http=fake) == "no Groq key"
    monkeypatch.setattr(settings, "groq_api_key", "test-key")
    assert ai_titles.step(session, NIGHT.replace(hour=15), http=fake) == "not in the night window"
    assert fake.asked == []
    down = FakeGroq(status=429)
    out = ai_titles.step(session, NIGHT, http=down, sleep=lambda s: None)
    assert out["asked"] == 0 and session.get(ProbeCache, "ait:workday analyst ii") is None  # asked again later


def test_old_and_already_asked_titles_are_not_asked(session, monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "test-key")
    ai_titles._reset_cache()
    _jobs(session, ["Old Systems Clerk"], found=NIGHT - timedelta(days=3))
    session.add(ProbeCache(company_key="ait:asked analyst", probed_at=NIGHT, found="no"))
    session.commit()
    _jobs_new = Company(name="B", ats="lever", slug="b", enabled=True)
    session.add(_jobs_new)
    session.commit()
    assert ai_titles.candidates(session, NIGHT) == {}


def test_apply_flags_keeps_a_title_the_ai_called_it(session):
    from app.pipeline.poller import apply_flags
    from app.prefs import get_prefs

    ai_titles._reset_cache()
    session.add(ProbeCache(company_key="ait:pantry manager", probed_at=NIGHT, found="it"))
    session.commit()
    c = Company(name="Acme", ats="lever", slug="acme", enabled=True)
    session.add(c)
    session.flush()
    j = Job(company_id=c.id, external_id="1", title="Pantry Manager", url="https://x/1", company_name="Acme",
            location="Austin, TX", first_seen_at=NIGHT, last_seen_at=NIGHT)
    prefs = get_prefs(session)
    session.add(j)
    apply_flags(session, j, prefs)
    assert j.it_role == "edge"
    ai_titles._reset_cache()
