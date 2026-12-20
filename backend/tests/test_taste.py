"""Best match learns from jobs a user applied to and jobs they removed as not a fit (app/pipeline/taste.py)."""
from datetime import timedelta

import numpy as np

from app.models import Application, Company, HiddenJob, Job, JobVector, ProbeCache, User, UserProfile, utcnow
from app.pipeline import scoring, taste


def _unit(*xs):
    v = np.zeros(8, dtype=np.float32)
    for i, x in enumerate(xs):
        v[i] = x
    return v / np.linalg.norm(v)


def _setup(session, applied=6, not_fit=5):
    user = User(email="t@example.com", password_hash="x", unsubscribe_token="tok")
    board = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add_all([user, board])
    session.flush()
    profile = UserProfile(user_id=user.id, resume_text="data engineer " * 20, version=1)
    session.add(profile)
    now = utcnow()
    ids = {"applied": [], "not_fit": []}
    for kind, n, vec in (("applied", applied, _unit(1, 0.1)), ("not_fit", not_fit, _unit(0.1, 1))):
        for i in range(n):
            job = Job(company_id=board.id, external_id=f"{kind}{i}", title=f"{kind} {i}", company_name="Acme",
                      url=f"https://x/{kind}{i}", fingerprint=f"fp{kind}{i}", company_key="acme", first_seen_at=now - timedelta(days=1), last_seen_at=now)
            session.add(job)
            session.flush()
            session.add(JobVector(job_id=job.id, vector=vec.tobytes(), described=True))
            if kind == "applied":
                session.add(Application(user_id=user.id, job_id=job.id, company="Acme", title=job.title,
                                        status="applied"))
            else:
                session.add(HiddenJob(user_id=user.id, job_id=job.id, reason="not_a_fit", created_at=now))
            ids[kind].append(job.id)
    session.commit()
    return user, profile, ids


def test_jobs_like_the_applied_ones_score_higher_and_like_removed_ones_lower(session):
    user, profile, _ = _setup(session)
    t = taste.taste(session, user.id, 1)
    assert t and t["applied"] == 6 and t["disliked"] is not None
    assert taste.points(t, _unit(1, 0.1)) == taste.MAX_POINTS
    assert taste.points(t, _unit(0.1, 1)) == -taste.MAX_POINTS
    assert taste.points(t, _unit(0, 0, 1)) == 0
    result = taste.adjust({"score": 80, "notes": []}, taste.points(t, _unit(1, 0.1)))
    assert result["score"] == 86 and "like jobs you applied to" in result["notes"]
    assert taste.adjust({"score": 98, "notes": []}, 6)["score"] == 100


def test_nothing_is_learned_from_too_few_answers(session):
    user, profile, _ = _setup(session, applied=4, not_fit=3)  # 7 < TASTE_MIN
    assert taste.taste(session, user.id, 1) is None
    assert taste.points(None, _unit(1)) == 0
    assert not taste.maybe_bump(session, profile)
    assert taste.adjust({"score": 70, "notes": []}, 0) == {"score": 70, "notes": []}


def test_jobs_are_rescored_when_enough_new_answers_come_in(session):
    user, profile, ids = _setup(session)
    assert taste.maybe_bump(session, profile) and profile.version == 2
    assert session.get(ProbeCache, f"taste:{user.id}").found == "11"
    assert not taste.maybe_bump(session, profile)  # nothing new
    now = utcnow()
    for job_id in ids["applied"][:5]:  # five more: tracker rows that are applied already don't count twice
        session.add(HiddenJob(user_id=user.id, job_id=job_id, reason="applied", created_at=now))
    session.commit()
    assert not taste.maybe_bump(session, profile)


def test_profile_view_carries_the_taste_for_scoring(session):
    user, profile, _ = _setup(session)
    view = scoring.profile_view(session, profile)
    assert view["taste"] is not None and view["taste"]["applied"] == 6


def test_the_nudge_is_measured_from_the_users_typical_job(session):
    """When every scored job looks like the applied ones, none is nudged: a preference, not a raise for all."""
    from app.models import JobMatch
    user, profile, ids = _setup(session, applied=10, not_fit=0)
    for job_id in ids["applied"]:
        session.add(JobMatch(user_id=user.id, job_id=job_id, profile_version=1, score=50, detail={}))
    board_id = session.get(Job, ids["applied"][0]).company_id
    now = utcnow()
    for i in range(15):  # 25 scored jobs in all, most like the applied ones
        job = Job(company_id=board_id, external_id=f"s{i}", title=f"s {i}", company_name="Acme", url=f"https://x/s{i}",
                  fingerprint=f"fps{i}", company_key="acme", first_seen_at=now, last_seen_at=now)
        session.add(job)
        session.flush()
        session.add(JobVector(job_id=job.id, vector=_unit(1, 0.1).tobytes(), described=True))
        session.add(JobMatch(user_id=user.id, job_id=job.id, profile_version=1, score=50, detail={}))
    session.commit()
    t = taste.taste(session, user.id, 1)
    assert t["disliked"] is None
    assert taste.points(t, _unit(1, 0.1)) == 0  # the typical job
    assert taste.points(t, _unit(0, 0, 1)) == -taste.MAX_POINTS  # far from what they apply to
