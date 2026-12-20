"""Jobs no source listed for UNSEEN_DAYS are closed (app/pipeline/unseen_close.py)."""
from datetime import timedelta

from sqlalchemy import select

from app.models import Company, Job, JobEvent, ProbeCache, utcnow
from app.pipeline import unseen_close


def _job(session, board, ext, seen_days_ago, closed=False):
    now = utcnow()
    job = Job(company_id=board.id, external_id=ext, title=f"Engineer {ext}", company_name=board.name, url=f"https://x/{ext}",
              fingerprint=f"fp{ext}", company_key="acme", first_seen_at=now - timedelta(days=60),
              last_seen_at=now - timedelta(days=seen_days_ago), closed_at=now if closed else None)
    session.add(job)
    return job


def test_jobs_unseen_for_45_days_close_once_a_night(session, monkeypatch):
    monkeypatch.setattr(unseen_close, "PAUSE_SECONDS", 0)
    board = Company(name="Acme", ats="workday", slug="acme|wd1|ext")
    off = Company(name="Old", ats="workday", slug="old|wd1|ext", enabled=False)
    session.add_all([board, off])
    session.flush()
    old, fresh, gone = _job(session, board, "1", 50), _job(session, board, "2", 10), _job(session, board, "3", 50, True)
    other = _job(session, off, "4", 50)  # switched-off sources close theirs after stale_days elsewhere
    session.commit()
    now = utcnow().replace(hour=8)
    assert unseen_close.step(session, now, dry_run=True) == {"due": 1, "closed": 0}
    assert unseen_close.step(session, now.replace(hour=15)) == {"skipped": True}  # only at night
    assert unseen_close.step(session, now)["closed"] == 1
    session.expire_all()
    assert old.closed_at is not None and fresh.closed_at is None and other.closed_at is None
    events = list(session.scalars(select(JobEvent).where(JobEvent.job_id == old.id)))
    assert [e.kind for e in events] == ["closed"] and "45 days" in events[0].detail
    assert unseen_close.step(session, now) == {"skipped": True}  # once a night
    assert session.get(ProbeCache, "unseenclose:last") is not None
