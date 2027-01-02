"""Store/plant boards (pipeline/store_boards) and the AI staffing review (pipeline/staffing_review)."""

import json
from datetime import datetime, timezone

from app import health
from app.config import settings
from app.models import Company, Job, ProbeCache
from app.pipeline import staffing_review, store_boards
from app.pipeline.poller import apply_flags
from app.prefs import get_prefs

NIGHT = datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)
_n = [0]


def _board(session, name, ats="workday"):
    c = Company(name=name, ats=ats, slug=name.lower().replace(" ", ""), enabled=True)
    session.add(c)
    session.flush()
    return c


def _job(session, board, title, role, desc="", kind=None):
    _n[0] += 1
    j = Job(company_id=board.id, external_id=f"x{_n[0]}", title=title, url=f"https://x/{_n[0]}",
            company_name=board.name, company_key=board.name.lower(), location="Austin, TX", us_eligible=True,
            fingerprint=f"f{_n[0]}", first_seen_at=NIGHT, last_seen_at=NIGHT, it_role=role, description=desc,
            described=bool(desc), employer_kind=kind)
    session.add(j)
    return j


def setup_function():
    store_boards._reset_cache()
    staffing_review._reset_cache()


def test_store_boards_hide_vague_titles_but_keep_it_jobs(session, monkeypatch):
    monkeypatch.setattr(store_boards, "MIN_OPEN", 20)
    chain = _board(session, "Burger Chain")
    for i in range(30):
        _job(session, chain, f"Crew Member {i}", "other")
    vague = _job(session, chain, "Project Manager", "edge")
    real = _job(session, chain, "Software Engineer", "tech")
    it_shop = _board(session, "Software Shop")
    for i in range(25):
        _job(session, it_shop, f"Backend Engineer {i}", "tech")
    kept = _job(session, it_shop, "Project Manager", "edge")
    session.commit()

    out = store_boards.step(session, now=NIGHT)
    assert out["boards"] == 0  # 1 IT job of 32 is over 1%: not a store board yet
    for i in range(80):
        _job(session, chain, f"Cashier {i}", "other")
    session.commit()
    out = store_boards.step(session, now=NIGHT, force=True)
    assert out["boards"] == 1 and out["hidden"] == 1
    session.expire_all()
    assert session.get(Job, vague.id).it_role == "other"
    assert session.get(Job, real.id).it_role == "tech"  # IT jobs stay
    assert session.get(Job, kept.id).it_role == "edge"  # another kind of board: untouched

    # a new vague job on the chain is hidden as it's saved
    store_boards._reset_cache()
    new = _job(session, chain, "Engineer", None)
    session.flush()
    apply_flags(session, new, get_prefs(session))
    assert new.it_role == "other"
    assert health.check_nightly_ai_boards(session, NIGHT).level == "ok"


def test_store_rule_covers_smaller_employers_with_almost_no_it_jobs(session):
    # 2027-01-02: Turner Construction, 84 jobs, 78 "Project Engineer"-type titles and one IT job.
    assert store_boards.qualifies(84, 1) and store_boards.qualifies(50, 1)
    assert not store_boards.qualifies(49, 0)  # too small to judge
    assert not store_boards.qualifies(189, 5)  # Doosan Digital Innovation: 2.6% IT stays
    assert not store_boards.qualifies(144, 3)  # UT Austin: 2.1%
    assert store_boards.qualifies(300, 2) and not store_boards.qualifies(300, 3)  # big boards: under 1%
    firm = _board(session, "Builders Inc")
    for i in range(60):
        _job(session, firm, f"Project Engineer {i}", "edge")
    real = _job(session, firm, "IS Technology Support Engineer", "tech")
    session.commit()
    out = store_boards.step(session, now=NIGHT)
    assert out["boards"] == 1 and out["hidden"] == 60
    session.expire_all()
    assert session.get(Job, real.id).it_role == "tech"


class FakeGroq:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def post(self, url, json=None, timeout=None, headers=None):  # noqa: A002
        self.calls.append(json)
        body = self.answers.pop(0)

        class R:
            status_code = 200

            @staticmethod
            def json():
                return {"choices": [{"message": {"content": body}}]}
        return R()


def test_staffing_review_switches_off_badges_and_clears(session, monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "test")
    body_shop = _board(session, "Prime IT Solutions")
    _job(session, body_shop, "Java Developer", "tech", "Our client in Dallas needs a Java developer. C2C ok.")
    _job(session, body_shop, "Data Engineer", "tech", "Contract role for our client.")
    agency = _board(session, "Talent Bridge")
    _job(session, agency, "Python Developer", "tech", "Build our product in Python and Django.")
    retailer = _board(session, "Express")
    _job(session, retailer, "Data Analyst", "tech", "Analyze our stores' sales.", kind="staffing")
    session.commit()
    integrator = _board(session, "Federal Services Group")
    _job(session, integrator, "Cloud Engineer", "tech", "Support our client, a federal agency, on AWS.")
    session.commit()
    fake = FakeGroq([json.dumps({"kind": "staffing", "confidence": "high", "evidence": "our client"}),
                     json.dumps({"kind": "staffing", "confidence": "low", "evidence": "name"}),
                     json.dumps({"kind": "direct", "confidence": "high", "evidence": "our stores"}),
                     json.dumps({"kind": "consulting", "confidence": "high", "evidence": "our client"})])
    out = staffing_review.step(session, now=NIGHT, http=fake, sleep=lambda s: None)
    assert out["asked"] == 4
    assert out["switched_off"] == [(body_shop.id, "Prime IT Solutions", "staffing")]
    session.expire_all()
    assert not session.get(Company, body_shop.id).enabled
    assert all(j.closed_at for j in session.query(Job).filter(Job.company_id == body_shop.id))
    assert {j.employer_kind for j in session.query(Job).filter(Job.company_id == agency.id)} == {"staffing"}
    assert {j.employer_kind for j in session.query(Job).filter(Job.company_id == retailer.id)} == {""}
    # a consultancy is never switched off, even when it writes "our client": it gets the badge
    assert session.get(Company, integrator.id).enabled
    assert {j.employer_kind for j in session.query(Job).filter(Job.company_id == integrator.id)} == {"consultancy"}
    # new jobs carry the verdict; each board is asked once; the night's run happens once
    staffing_review._reset_cache()
    assert staffing_review.label_for(session, agency.id) == "staffing"
    assert staffing_review.label_for(session, retailer.id) == ""
    assert staffing_review.step(session, now=NIGHT, http=fake) == "done today"
    assert session.get(ProbeCache, staffing_review.LAST).found.startswith("asked 4")


def test_staffing_review_needs_a_key_and_the_night(session, monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
    assert staffing_review.step(session, now=NIGHT) == "no Groq key"
    monkeypatch.setattr(settings, "groq_api_key", "test")
    assert staffing_review.step(session, now=NIGHT.replace(hour=15)) == "not the hour"


def test_placement_wording():
    p = staffing_review._PLACEMENT
    for t in ("Our client is seeking", "for one of our clients", "C2C", "corp-to-corp", "W2 only",
              "staff augmentation", "end client", "on behalf of our client", "Client prefers consultants",
              "a placement for someone", "contract for a direct client", "work at the client site"):
        assert p.search(t), t
    for t in ("We serve our customers", "client-facing role", "Clients trust our team"):
        assert not p.search(t), t
