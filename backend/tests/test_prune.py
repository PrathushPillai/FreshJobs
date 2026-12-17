"""The nightly prune: non-IT jobs closed 60+ days ago are deleted with their rows elsewhere; IT jobs, recent
closings and anything a person touched stay."""

from datetime import timedelta

from sqlalchemy import select

from app.models import Application, Company, Job, JobEvent, JobLocation, ProbeCache
from app.pipeline import prune
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from tests.test_api import nj


def _setup(session, now):
    c = Company(name="Acme", ats="lever", slug="acme")
    session.add(c)
    session.flush()
    prefs = get_prefs(session)
    process_company(session, c, [], prefs, now - timedelta(days=200))
    jobs = [nj("old-other", "Line Cook", "Austin, TX"), nj("old-it", "Data Engineer", "Austin, TX"),
            nj("new-other", "Line Cook II", "Austin, TX"), nj("tracked", "Barista", "Austin, TX"),
            nj("open-other", "Cashier", "Austin, TX")]
    process_company(session, c, jobs, prefs, now - timedelta(days=150))
    session.commit()
    by = {j.external_id: j for j in session.scalars(select(Job).where(Job.company_id == c.id))}
    for key, role, closed in (("old-other", "other", 90), ("old-it", "tech", 90), ("new-other", "other", 10),
                              ("tracked", "other", 90), ("open-other", "other", None)):
        by[key].it_role = role
        by[key].closed_at = now - timedelta(days=closed) if closed else None
    session.add(Application(user_id=None, job_id=by["tracked"].id, company="Acme", title="Barista", url="",
                            location="", status="applied", notes="", contact=""))
    session.commit()
    return by


def test_prune_deletes_only_old_closed_non_it_jobs_nobody_touched(session, now):
    by = _setup(session, now)
    gone = by["old-other"].id
    assert prune.candidates(session, now) == [gone]
    assert prune.step(session, now, dry_run=True)["would_delete"] == 1
    out = prune.step(session, now, force=True)
    assert out["deleted"] == 1 and out["left_for_tomorrow"] == 0
    session.expire_all()
    left = {j.external_id for j in session.scalars(select(Job))}
    assert left == {"old-it", "new-other", "tracked", "open-other"}
    assert session.scalars(select(JobEvent).where(JobEvent.job_id == gone)).first() is None
    assert session.scalars(select(JobLocation).where(JobLocation.job_id == gone)).first() is None
    assert session.get(ProbeCache, "prune:last") is not None


def test_prune_runs_once_a_night_in_its_hours(session, now):
    _setup(session, now)
    night = now.replace(hour=prune.RUN_HOURS_UTC.start, minute=5)
    assert prune.step(session, night.replace(hour=15)) == "not the hour"
    assert prune.step(session, night)["deleted"] == 1
    assert prune.step(session, night + timedelta(minutes=60)) == "done today"


def test_prune_stops_after_its_time_and_leaves_the_rest(session, now, monkeypatch):
    _setup(session, now)
    monkeypatch.setattr(prune, "BATCH", 1)
    assert prune.delete_jobs(session, prune.candidates(session, now), max_seconds=-1, pause=0) == 0
