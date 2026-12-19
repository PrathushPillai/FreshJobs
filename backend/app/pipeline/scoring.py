"""Scores the "For you" jobs against the user's resume (app/matching.py), in the background.

Each job's embedding is computed once (JobVector) and reused; a new resume only needs a dot product per job.
`refresh()` runs after a resume upload or profile edit, at startup and after each fast poll (new jobs).
`refresh_in_background()` runs it in a separate, low-priority process (`python -m app.pipeline.scoring`): inside
the busy backend, embedding ran at ~1 job/s (the pollers compete for the GIL and CPU), on its own at ~6 jobs/s.
One process at a time (an exclusive lock on `scoring.lock`); it repeats until nothing is left to score, so new
jobs and profile changes made meanwhile are picked up. Progress goes to `scoring.json` (`status()`).
`ensure_scores()` scores a page of other jobs (a search) on demand, in the backend.
"""

import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np
from sqlalchemy import and_, exists, or_, select, text
from sqlalchemy.orm import Session, selectinload

from app import matching
from app.db import SessionLocal
from app.models import Job, JobLocation, JobMatch, JobVector, UserProfile
from app.pipeline import taste
from app.pipeline.search import expand_query
from app.prefs import get_prefs

log = logging.getLogger(__name__)
_lock = threading.Lock()
BATCH = 64  # saved per batch, so progress shows and a restart loses little
progress: dict = {"running": False, "scored": 0, "total": 0, "user_id": None}


def get_profile(session: Session, user_id: int | None = None) -> UserProfile | None:
    """A user's resume profile (None until they upload one). Without a user: the row from before accounts."""
    if user_id is None:
        return session.get(UserProfile, 1)
    return session.scalar(select(UserProfile).where(UserProfile.user_id == user_id))


def profile_view(session: Session, profile: UserProfile) -> dict:
    """What score() needs to know about the user. Target roles: the resume's plus the "Your roles" list."""
    prefs = get_prefs(session, profile.user_id) if profile.user_id else get_prefs(session)
    targets = list(dict.fromkeys([*(profile.target_roles or []), *(prefs.include_keywords or [])]))
    related = sorted({t for role in targets for t in expand_query(role)[1:]} - set(targets))
    return {
        "skills": profile.skills or [], "years": profile.years, "degree": profile.degree or "",
        "target_roles": targets, "related_roles": related, "needs_sponsorship": profile.needs_sponsorship,
        "locations": profile.locations or [], "version": profile.version, "user_id": profile.user_id,
        "vector": np.frombuffer(profile.vector, dtype=np.float32) if profile.vector else None,
        "taste": taste.taste(session, profile.user_id, profile.version or 0),
    }


def _job_view(job: Job, view: dict) -> dict:
    from app.pipeline.filters import role_matches

    return {
        "title": job.title, "description": job.description or "", "min_years": job.min_years,
        "no_sponsor": job.no_sponsor, "student_visa": job.student_visa, "remote": job.remote,
        "places": [(p.state, p.city) for p in job.places],
        "related_role": bool(view["related_roles"]) and role_matches(job.title or "", view["related_roles"], []),
    }


def _upsert(session: Session, model, rows: list[dict], keys: list[str]) -> None:
    """Insert rows, or update the ones that exist, in one statement.

    session.merge looks a row up and then inserts it, so two writers at once (the job panel's request, a second
    request for the same job, the scoring process) both found nothing and both inserted: "UNIQUE constraint
    failed: job_vectors.job_id", and opening a job answered 500 (cloud server, 2026-11-12).
    """
    if not rows:
        return
    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    elif dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        for row in rows:
            session.merge(model(**row))
        return
    for start in range(0, len(rows), 100):  # well under SQLite's limit on bound values
        stmt = insert(model.__table__).values(rows[start:start + 100])
        stmt = stmt.on_conflict_do_update(index_elements=keys,
                                          set_={c: stmt.excluded[c] for c in rows[0] if c not in keys})
        session.execute(stmt)
    # Copies already loaded in this session would keep their old values: reload them on next use.
    from sqlalchemy.orm.util import identity_key

    for row in rows:
        obj = session.identity_map.get(identity_key(model, tuple(row[k] for k in keys)))
        if obj is not None:
            session.expire(obj)


def _vectors(session: Session, jobs: list[Job]) -> dict[int, np.ndarray]:
    """Embeddings for these jobs, computing and saving the missing ones."""
    ids = [j.id for j in jobs]
    have = {jid: np.frombuffer(v, dtype=np.float32) for jid, v in session.execute(
        select(JobVector.job_id, JobVector.vector).where(JobVector.job_id.in_(ids)))}
    todo = [j for j in jobs if j.id not in have]
    if todo:
        vectors = matching.embed([matching.job_text(j.title, j.description or "") for j in todo])
        for job, vec in zip(todo, vectors):
            have[job.id] = vec
        _upsert(session, JobVector, [{"job_id": job.id, "vector": vec.astype(np.float32).tobytes(),
                                      "described": bool(job.described)} for job, vec in zip(todo, vectors)], ["job_id"])
    return have


def _score_jobs(session: Session, jobs: list[Job], view: dict) -> list[JobMatch]:
    vectors = _vectors(session, jobs)
    rows = []
    for job in jobs:
        cos = float(np.dot(view["vector"], vectors[job.id])) if view["vector"] is not None else None
        result = taste.adjust(matching.score(view, _job_view(job, view), cos),
                              taste.points(view.get("taste"), vectors[job.id]))
        rows.append(JobMatch(user_id=view["user_id"], job_id=job.id, profile_version=view["version"], score=result["score"], detail=result))
    _upsert(session, JobMatch, [{"user_id": r.user_id, "job_id": r.job_id, "profile_version": r.profile_version,
                                 "score": r.score, "detail": r.detail} for r in rows], ["user_id", "job_id"])
    return rows


def _saved(session: Session, profile: UserProfile, job_ids: list[int]) -> dict[int, JobMatch]:
    return {m.job_id: m for m in session.scalars(
        select(JobMatch).where(JobMatch.user_id == profile.user_id, JobMatch.job_id.in_(job_ids),
                               JobMatch.profile_version == profile.version))}


def stored_scores(session: Session, job_ids: list[int], user_id: int | None) -> dict[int, JobMatch]:
    """This user's saved matches for these jobs; scores nothing (lists never wait for embedding)."""
    profile = get_profile(session, user_id) if user_id else None
    if not profile or not profile.resume_text or not job_ids:
        return {}
    return _saved(session, profile, job_ids)


def ensure_scores(session: Session, job_ids: list[int], user_id: int | None) -> dict[int, JobMatch]:
    """This user's matches for these jobs (a page of results), scoring the ones not scored for their profile."""
    profile = get_profile(session, user_id) if user_id else None
    if not profile or not profile.resume_text or not job_ids:
        return {}
    found = _saved(session, profile, job_ids)
    missing = [i for i in job_ids if i not in found]
    if missing:
        view = profile_view(session, profile)
        jobs = list(session.scalars(select(Job).where(Job.id.in_(missing)).options(selectinload(Job.places), selectinload(Job.text_row))))
        for row in _score_jobs(session, jobs, view):
            found[row.job_id] = row
        session.commit()
    return found


def _state_dir() -> Path:
    d = Path(matching._models_dir())
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_progress() -> None:
    try:
        (_state_dir() / "scoring.json").write_text(json.dumps(progress))
    except OSError:
        pass


def _try_lock():
    """An exclusive lock on scoring.lock (held by the scoring process while it runs), or None if taken."""
    f = open(_state_dir() / "scoring.lock", "a+")
    try:
        if sys.platform == "win32":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def _release(f) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    f.close()


def status() -> dict:
    """The scoring process's progress: {running, scored, total}."""
    lock = _try_lock()
    if lock is not None:  # nobody holds it: not running
        _release(lock)
        return {**progress, "running": False}
    try:
        return {**json.loads((_state_dir() / "scoring.json").read_text()), "running": True}
    except (OSError, ValueError):
        return {"running": True, "scored": 0, "total": 0}


def refresh() -> int:
    """For every user with a resume: score their open US For you jobs (newest first) not yet scored for their
    current profile. Returns how many were scored in all."""
    if not _lock.acquire(blocking=False):
        return 0  # already running; it picks up the latest profile versions as it goes
    try:
        with SessionLocal() as session:
            users = [p.user_id for p in session.scalars(select(UserProfile).where(UserProfile.user_id.is_not(None)))
                     if p.resume_text]
        return sum(_refresh_user(u) for u in users)
    finally:
        progress["running"] = False
        _save_progress()
        _lock.release()


def _refresh_user(user_id: int) -> int:
    from app.pipeline.filters import role_matches

    scored = 0
    try:
        with SessionLocal() as session:
            profile = get_profile(session, user_id)
            if not profile or not profile.resume_text:
                return 0
            taste.maybe_bump(session, profile)  # enough new applied / not-a-fit answers: rescore everything with them
            view = profile_view(session, profile)
            prefs = get_prefs(session, user_id)
            current = exists().where(JobMatch.user_id == user_id, JobMatch.job_id == Job.id,
                                     JobMatch.profile_version == view["version"])
            # Job.role_match is "someone's For you"; this user's own roles pick their jobs from it.
            rows = session.execute(
                select(Job.id, Job.title).where(Job.closed_at.is_(None), Job.is_repost.is_(False), Job.role_match.is_(True),
                                                Job.us_eligible.is_(True), ~current)
                .order_by(Job.id.desc())).all()
            todo = [i for i, t in rows if role_matches(t or "", prefs.include_keywords, prefs.exclude_keywords)]
        progress.update(running=True, scored=0, total=len(todo), user_id=user_id)
        _save_progress()
        for start in range(0, len(todo), BATCH):
            with SessionLocal() as session:
                profile = get_profile(session, user_id)
                if not profile or profile.version != view["version"]:
                    break  # the resume or profile changed: the next refresh starts over with it
                jobs = list(session.scalars(
                    select(Job).where(Job.id.in_(todo[start:start + BATCH])).options(selectinload(Job.places), selectinload(Job.text_row))))
                scored += len(_score_jobs(session, jobs, view))
                session.commit()
            progress["scored"] = scored
            _save_progress()
        log.info("Scored %d jobs against user %d's resume", scored, user_id)
        return scored
    except Exception:
        log.exception("Scoring jobs against user %d's resume failed", user_id)
        return scored


PREPARE_HOURS = 48  # newest IT jobs prepared ahead (their embeddings), so All jobs' rings fill in fast
PREPARE_PER_RUN = 1500  # a run at the lowest CPU priority; the next fast poll starts another


def prepare_vectors(hours: float = PREPARE_HOURS, limit: int = PREPARE_PER_RUN) -> int:
    """Embed the newest open US IT jobs that have no embedding yet. Embeddings don't depend on the user, and the
    For-you scoring above covers only people's own roles, so a job opened from All jobs was embedded while the
    person waited: 20 such jobs took ~7 s on the server (scoring them once embedded: 0.4 s), 2026-12-16."""
    from datetime import datetime, timedelta, timezone

    with SessionLocal() as session:
        if not session.scalar(select(UserProfile.user_id).where(UserProfile.user_id.is_not(None),
                                                                UserProfile.resume_text != "").limit(1)):
            return 0  # nobody has a resume: no score needs them
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        ids = [r[0] for r in session.execute(
            select(Job.id).where(Job.closed_at.is_(None), Job.is_repost.is_(False), Job.first_seen_at >= cutoff,
                                 or_(Job.it_role.is_(None), Job.it_role != "other"))  # index-only (by_found_v2)
            .order_by(Job.first_seen_at.desc()).limit(limit * 4))]
        have: set[int] = set()
        for i in range(0, len(ids), 500):
            have |= {r[0] for r in session.execute(select(JobVector.job_id).where(JobVector.job_id.in_(ids[i:i + 500])))}
        todo = [i for i in ids if i not in have][:limit]
    done = 0
    for start in range(0, len(todo), BATCH):
        with SessionLocal() as session:
            jobs = list(session.scalars(select(Job).where(Job.id.in_(todo[start:start + BATCH])).options(selectinload(Job.text_row))))
            _vectors(session, jobs)
            session.commit()
            done += len(jobs)
    if done:
        log.info("Prepared embeddings for %d new IT jobs", done)
    return done


def refresh_in_background() -> None:
    """Start the scoring process unless it's already running (it picks up new work before it exits)."""
    lock = _try_lock()
    if lock is None:
        return
    _release(lock)  # the child takes it; a second start in between finds nothing left and exits at once
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW
    backend = Path(__file__).resolve().parent.parent.parent
    subprocess.Popen([sys.executable, "-m", "app.pipeline.scoring"], cwd=backend, creationflags=flags,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)


def repair_resumes(session: Session) -> int:
    """repair_resume for every saved profile; returns how many were repaired."""
    return sum(repair_resume(session, p) for p in list(session.scalars(select(UserProfile))))


def repair_resume(session: Session, profile: UserProfile | None = None) -> bool:
    """Re-space a saved resume whose words ran together (matching.respace), once. Fields the user edited are kept:
    a field is replaced only if it still equals what the old text gave. Bumps the version, so jobs are rescored."""
    from datetime import date

    profile = profile or get_profile(session)
    if not profile or not profile.resume_text or matching.spacing(profile.resume_text) >= matching.WELL_SPACED:
        return False
    old, new = profile.resume_text, matching.respace(profile.resume_text)
    if matching.spacing(new) <= matching.spacing(old):
        return False
    today = date.today()
    old_skills, new_skills = matching.extract_skills(old), matching.extract_skills(new)
    if list(profile.skills or []) == old_skills:
        profile.skills = new_skills
    else:  # edited: keep the user's list, add what the clean text adds
        profile.skills = list(dict.fromkeys([*(profile.skills or []), *[s for s in new_skills if s not in old_skills]]))
    if profile.years == matching.resume_years(old, today):
        profile.years = matching.resume_years(new, today)
    if (profile.degree or "") == matching.resume_degree(old):
        profile.degree = matching.resume_degree(new)
    if list(profile.target_roles or []) == matching.resume_roles(old):
        profile.target_roles = matching.resume_roles(new)
    profile.resume_text = new
    profile.vector = matching.embed([matching.resume_for_embedding(new)])[0].tobytes()
    profile.version = (profile.version or 0) + 1
    session.commit()
    log.info("Re-spaced the saved resume (%.1f%% -> %.1f%% spaces) and rescoring", 100 * matching.spacing(old), 100 * matching.spacing(new))
    return True


EMBED_MARKER = "resume-embed:name-blind-v1"  # probe_cache key: saved resumes re-embedded name-blind once


def reembed_resumes(session: Session) -> int:
    """Re-embed every saved resume with the current matching.resume_for_embedding (name-blind since 2026-12-11),
    once per database, bumping each profile's version so its jobs are rescored. Returns how many."""
    from app.models import ProbeCache

    if session.get(ProbeCache, EMBED_MARKER):
        return 0
    done = 0
    for p in list(session.scalars(select(UserProfile).where(UserProfile.resume_text.is_not(None)))):
        if not (p.resume_text or "").strip():
            continue
        p.vector = matching.embed([matching.resume_for_embedding(p.resume_text)])[0].tobytes()
        p.version = (p.version or 0) + 1
        done += 1
    session.add(ProbeCache(company_key=EMBED_MARKER))
    session.commit()
    if done:
        log.info("Re-embedded %d saved resumes name-blind; rescoring", done)
    return done


SCORING_NICE = 19  # the lowest CPU priority (Unix); on Windows the parent starts it BELOW_NORMAL


def lower_priority() -> bool:
    """Run at the lowest CPU priority, so scoring only uses spare CPU. True if lowered (Unix only).

    On the 2-vCPU cloud server (2026-11-11) the scoring process ran at the fast lane's priority after the
    slow lane found 6,000 new jobs: it took 98% of a CPU for over an hour (embedding each job), and a fast
    poll saved only ~660 of ~12,900 due boards.
    """
    if not hasattr(os, "nice"):
        return False
    try:
        os.nice(SCORING_NICE)
        return True
    except OSError:
        return False


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    lower_priority()
    lock = _try_lock()
    if lock is None:
        return  # another scoring process is running
    try:
        with SessionLocal() as session:
            repair_resumes(session)  # resumes saved before re-spacing existed
            reembed_resumes(session)  # resumes embedded with their name and contact lines
        while refresh() > 0:  # again, for jobs found or a profile changed while scoring
            pass
        prepare_vectors()  # then the newest IT jobs outside everyone's For you (All jobs, searches)
    finally:
        _release(lock)


if __name__ == "__main__":
    main()
