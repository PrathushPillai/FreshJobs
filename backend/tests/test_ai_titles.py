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


def _jobs(session, titles, *, found=NIGHT - timedelta(hours=3), role="other", slug="acme"):
    c = Company(name="Acme", ats="lever", slug=slug, enabled=True)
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
    assert out == {"candidates": 2, "asked": 2, "called_it": 1, "jobs_kept": 2, "edge_candidates": 0, "edge_asked": 0,
                   "edge_not_it": 0, "edge_jobs_hidden": 0}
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


class FakeEdgeGroq(FakeGroq):
    """Answers the "could be IT" review: not_it for titles with any of `no_words`, unclear for `unclear_words`, else it.
    The rescue review (other titles) gets it=False for everything."""

    def __init__(self, no_words=(), unclear_words=()):
        super().__init__()
        self.no_words, self.unclear_words = no_words, unclear_words

    def post(self, url, json=None, timeout=None, headers=None):
        lines = json["messages"][1]["content"].splitlines()
        titles = [line.split(". ", 1)[1] for line in lines]
        self.asked += titles
        if "label" not in str(json["response_format"]):
            return FakeResponse(200, {"items": [{"i": i, "it": False} for i in range(len(titles))]})

        def label(t):
            t = t.lower()
            return "not_it" if any(w in t for w in self.no_words) else "unclear" if any(w in t for w in self.unclear_words) else "it"
        return FakeResponse(200, {"items": [{"i": i, "label": label(t)} for i, t in enumerate(titles)]})


def test_could_be_it_titles_called_clearly_not_it_are_hidden_and_later_ones_too(session, monkeypatch):
    from app.pipeline import poller

    monkeypatch.setattr(settings, "groq_api_key", "test-key")
    ai_titles._reset_cache()
    jobs = _jobs(session, ["Product Designer", "Product Designer", "Consultant", "Senior FPGA Engineer", "Production Planner"],
                 role="edge")
    kept_by_person = _jobs(session, ["Production Planner"], role="kept", slug="acme2")[0]
    fake = FakeEdgeGroq(no_words=("designer", "planner"), unclear_words=("consultant",))
    out = ai_titles.step(session, NIGHT, http=fake, sleep=lambda s: None)
    assert out["edge_asked"] == 4 and out["edge_not_it"] == 2 and out["edge_jobs_hidden"] == 3
    session.expire_all()
    roles = {j.title + str(j.id): session.get(Job, j.id).it_role for j in jobs}
    assert sorted(roles.values()) == ["edge", "edge", "other", "other", "other"]
    assert session.get(Job, kept_by_person.id).it_role == "kept"  # a person's "This is an IT job" wins
    assert session.get(ProbeCache, "aie:product designer").found == "no"
    assert session.get(ProbeCache, "aie:consultant").found == "unclear"
    # asked once: tomorrow's run asks nothing again
    fake2 = FakeEdgeGroq(no_words=("designer",))
    session.delete(session.get(ProbeCache, f"ait-run:{NIGHT.date().isoformat()}"))
    session.commit()
    assert ai_titles.step(session, NIGHT, http=fake2, sleep=lambda s: None)["edge_asked"] == 0
    # a new job with a title called not IT is hidden as it's saved
    ai_titles._reset_cache()
    assert poller._ai_rejected(session, "product designer") and not poller._ai_rejected(session, "Consultant")


class RefusingEdgeGroq(FakeEdgeGroq):
    """Like FakeEdgeGroq, but any batch holding a title with `refuse_word` comes back 400 ("I can't provide that"),
    and the first request is a 429 with a short Retry-After."""

    def __init__(self, refuse_word, **kw):
        super().__init__(**kw)
        self.refuse_word, self.calls, self.sent_429 = refuse_word, 0, False

    def post(self, url, json=None, timeout=None, headers=None):
        self.calls += 1
        if not self.sent_429:
            self.sent_429 = True
            r = FakeResponse(429)
            r.headers = {"retry-after": "2"}
            return r
        if self.refuse_word in json["messages"][1]["content"].lower():
            return FakeResponse(400)
        return super().post(url, json=json, timeout=timeout, headers=headers)


def test_a_title_the_model_refuses_does_not_stop_the_rest_of_its_batch(session, monkeypatch):
    """2026-12-16: one title made gpt-oss refuse the whole batch (400 json_validate_failed), and the night's review
    of 2,400 could-be-IT titles asked nothing. The batch is now split until that title is alone."""
    monkeypatch.setattr(settings, "groq_api_key", "test-key")
    ai_titles._reset_cache()
    titles = ["Product Designer", "Firearms Range Officer", "Senior FPGA Engineer", "Production Planner", "Consultant"]
    _jobs(session, titles, role="edge")
    fake = RefusingEdgeGroq("firearms", no_words=("designer", "planner"))
    slept = []
    out = ai_titles.step(session, NIGHT, http=fake, sleep=slept.append)
    assert 2.0 in slept  # waited out the 429
    assert out["edge_asked"] == 5 and out["edge_not_it"] == 2
    assert session.get(ProbeCache, "aie:firearms range officer").found == "unclear"  # remembered, never asked again
    assert session.get(ProbeCache, "aie:product designer").found == "no"


def test_the_model_can_never_hide_titles_with_an_it_word_or_a_bare_generic_role():
    from app.pipeline.ai_titles import never_hide

    # Called "not IT" by gpt-oss-20b in a dry run on real titles (2026-12-15): all must stay.
    for t in ("Post Silicon Validation Engineer", "HRIS Analyst", "Disaster Recovery Analyst", "USA_Engineer",
              "Lead Business Analyst*", "Electrical Engineer", "RF Requirements and Standards Engineer",
              "UI/UX Design Consultant", "Camera Systems Engineering Intern", "Controls Engineer", "Design Engineer",
              "Technician III", "Architect, Federal", "Technical Services Consultant - Healthcare",
              # product roles are "could be IT" on purpose (2026-12-16: called not IT by the model)
              "Senior Product Manager, Payment Reporting", "Sr. Product Owner", "Founding Head of Product",
              "Director, Product Marketing - Trust & Security", "Technical Program Manager", "Manager, Engineering (Football)",
              "2027 Summer Intern - Computational Biology & Medicine", "Oracle Fusion Finance Functional - Cost Management",
              "Director of Business Systems", "Senior Scientist, Biostatistics, Early Development Statistics",
              "Senior Specialist, Quantum Photonics", "Director, Web Strategy & Experience (Remote)", "VP FinOps",
              "Senior User Experience Researcher", "Mission Systems & Autonomy Engineer (Mid-Level or Senior)",
              # and from its first live run: HealthShare (InterSystems), applied scientists, OR, CFD
              "HealthShare Engineer (Remote Opportunity)", "Senior Applied Scientist", "Operations Research Analyst",
              "Communication Systems Technician", "Agent Product Manager", "CFD Engineer III/IV - Weapons Performance",
              # a sample of 50 hidden jobs (2026-12-16): data analysis and technical pre-sales roles
              "Messaging Consultant", "Sales Engineer, Healthcare", "Senior Media Analyst, Predicts",
              "Business & Operations Analyst", "Business Operations Analyst",
              # the 120-day review (2026-12-17)
              "Manager, Financial Systems", "Sr. Technical Account Manager, Sr. TAM", "GRC Engineer", "ISSE",
              "Infra Delivery Install Technician", "Implementation Consultant - Revenue Cycle", "Systems Program Manager"):
        assert never_hide(t), t
    for t in ("Senior Product Designer", "Production Planner", "Construction Senior Project Manager",
              "Senior Financial Analyst", "Landscape Architect", "Relief Licensed Clinical Social Worker"):
        assert not never_hide(t), t


def test_titles_the_ai_wrongly_hid_on_2026_12_20_are_never_hidden():
    from app.pipeline import ai_titles
    for t in ["healthcare claims automation tester", "senior analyst, mis", "i3 insider risk analyst, emea",
              "technical project manager (kalispell, mt)", "member of the research staff"]:
        assert ai_titles.never_hide(t), t
    assert not ai_titles.never_hide("senior trade analyst")
