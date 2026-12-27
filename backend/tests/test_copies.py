"""A hidden copy comes back once the job it copies has closed (app/pipeline/copies.py)."""
from datetime import timedelta

from sqlalchemy import select

from app.models import Company, Job, JobEvent, utcnow
from app.pipeline import copies


def _job(session, board, ext, *, closed=False, of=None, described=True):
    now = utcnow()
    job = Job(company_id=board.id, external_id=ext, title="Data Engineer", company_name="Acme", url=f"https://x/{ext}",
              fingerprint=f"fp{ext}", company_key="acme", first_seen_at=now, last_seen_at=now,
              closed_at=now if closed else None, is_repost=of is not None, repost_of_id=of.id if of else None,
              described=described)
    session.add(job)
    session.flush()
    if of is not None:
        session.add(JobEvent(job_id=job.id, kind="duplicate", at=now))
    return job


def test_a_copy_comes_back_when_its_original_closes_and_only_one_copy_per_original(session):
    wd = Company(name="Acme", ats="workday", slug="acme|wd1|ext")
    phenom = Company(name="Acme", ats="phenom", slug="jobs.acme.com/us/en")
    simplify = Company(name="Simplify", ats="simplify", slug="new-grad")
    session.add_all([wd, phenom, simplify])
    session.flush()
    closed_orig = _job(session, wd, "1", closed=True)
    own_copy = _job(session, phenom, "p1", of=closed_orig)
    agg_copy = _job(session, simplify, "s1", of=closed_orig)
    open_orig = _job(session, wd, "2")
    still_copy = _job(session, phenom, "p2", of=open_orig)
    closed_orig2 = _job(session, wd, "3", closed=True)
    stale_copy = _job(session, phenom, "p3", of=closed_orig2)
    stale_copy.last_seen_at = utcnow() - timedelta(days=copies.SEEN_DAYS + 1)
    session.commit()

    assert copies.step(session, dry_run=True)["shown"] == 1
    out = copies.step(session)
    assert out == {"shown": 1, "repointed": 1}
    session.expire_all()
    assert own_copy.is_repost is False and own_copy.repost_of_id is None
    assert not session.scalars(select(JobEvent).where(JobEvent.job_id == own_copy.id)).all()
    # the aggregator's copy now copies the employer's own board's job and stays hidden
    assert agg_copy.is_repost is True and agg_copy.repost_of_id == own_copy.id
    # a copy of a job still open elsewhere stays hidden
    assert still_copy.is_repost is True
    # a copy its own source stopped listing stays hidden too
    assert stale_copy.is_repost is True
    assert copies.step(session) == {"shown": 0, "repointed": 0}
