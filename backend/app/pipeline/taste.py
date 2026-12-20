"""Learning from what a user does with jobs (2026-12-19, the user's idea): jobs they applied to (the tracker, the
"Did you apply?" prompt, "Already applied elsewhere") and jobs they removed as "not a fit" / "not interested" teach
Best match what they actually go for. All local: the jobs' own embeddings (the same bge-small vectors as the fit
part), no AI service.

liked = the mean of the applied jobs' vectors, disliked = the mean of the not-a-fit ones (when there are enough).
A job's nudge is how much closer it is to liked than to disliked (or than to a neutral cosine when nothing was
removed yet), measured from the user's own typical job (the median over a sample of jobs already scored for them,
`center`), scaled to at most +/-MAX_POINTS. Without that center every For-you job sat closer to "applied data jobs"
than a fixed 0.66 and 11,424 of 32,139 got the full +6 (2026-12-19): a raise for everyone, not a preference. Only from TASTE_MIN examples (with MIN_APPLIED applied) on, and the
user's jobs are rescored each time TASTE_STEP more have come in (`maybe_bump`, run by the scoring process).
"""
from __future__ import annotations

import logging
import time

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Application, HiddenJob, Job, JobMatch, JobVector, ProbeCache, UserProfile, utcnow

log = logging.getLogger(__name__)

TASTE_MIN = 10  # examples (applied + not a fit) before Best match leans on them
MIN_APPLIED = 3
MIN_DISLIKED = 3  # not-a-fit jobs before they count as their own side
TASTE_STEP = 5  # rescore every job again after this many new examples
MAX_POINTS = 6
SCALE = 60  # points per unit of cosine difference: same-role jobs sit ~0.70-0.75, neighbours ~0.66
NEUTRAL = 0.66  # what "liked" is compared with when nothing was removed yet
NOT_A_FIT = ("not_a_fit", "not_interested")
CENTER_SAMPLE = 500  # the user's newest scored jobs, for their typical closeness
_cache: dict[tuple[int, int], tuple[float, dict | None]] = {}
CACHE_SECONDS = 600


def examples(session: Session, user_id: int) -> tuple[list[int], list[int]]:
    """(applied job ids, not-a-fit job ids) for a user."""
    applied = {j for j in session.scalars(select(Application.job_id).where(
        Application.user_id == user_id, Application.job_id.is_not(None), Application.status != "saved"))}
    hidden = session.execute(select(HiddenJob.job_id, HiddenJob.reason).where(HiddenJob.user_id == user_id)).all()
    applied |= {j for j, r in hidden if r == "applied"}
    disliked = {j for j, r in hidden if r in NOT_A_FIT} - applied
    return sorted(applied), sorted(disliked)


def _mean(vectors: list[np.ndarray]) -> np.ndarray | None:
    if not vectors:
        return None
    m = np.mean(np.stack(vectors), axis=0)
    norm = float(np.linalg.norm(m))
    return (m / norm).astype(np.float32) if norm else None


def taste(session: Session, user_id: int | None, version: int = 0) -> dict | None:
    """{"liked": vector, "disliked": vector or None, "applied": n, "disliked_n": n} once there are enough examples,
    else None. Cached per user and profile version for CACHE_SECONDS."""
    if not user_id:
        return None
    hit = _cache.get((user_id, version))
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    from app.pipeline.scoring import _vectors

    applied, disliked = examples(session, user_id)
    out = None
    if len(applied) + len(disliked) >= TASTE_MIN and len(applied) >= MIN_APPLIED:
        jobs = list(session.scalars(select(Job).where(Job.id.in_(applied + disliked))))
        vectors = _vectors(session, jobs) if jobs else {}
        liked = _mean([vectors[j] for j in applied if j in vectors])
        bad = [vectors[j] for j in disliked if j in vectors]
        if liked is not None:
            out = {"liked": liked, "disliked": _mean(bad) if len(bad) >= MIN_DISLIKED else None,
                   "applied": len(applied), "disliked_n": len(disliked), "center": 0.0}
            sample = [np.frombuffer(v, dtype=np.float32) for v in session.scalars(
                select(JobVector.vector).where(JobVector.job_id.in_(
                    select(JobMatch.job_id).where(JobMatch.user_id == user_id)
                    .order_by(JobMatch.job_id.desc()).limit(CENTER_SAMPLE))))]
            if len(sample) >= 20:
                out["center"] = float(np.median([_delta(out, v) for v in sample]))
    _cache[(user_id, version)] = (time.monotonic(), out)
    return out


def _delta(t: dict, vector: np.ndarray) -> float:
    like = float(np.dot(t["liked"], vector))
    return like - (float(np.dot(t["disliked"], vector)) if t["disliked"] is not None else NEUTRAL)


def points(t: dict | None, vector: np.ndarray | None) -> int:
    """The nudge for one job: -MAX_POINTS..+MAX_POINTS, 0 for the user's typical job."""
    if not t or vector is None:
        return 0
    d = _delta(t, vector) - t.get("center", 0.0)
    return int(round(max(-MAX_POINTS, min(MAX_POINTS, SCALE * d))))


def adjust(result: dict, pts: int) -> dict:
    """Apply a nudge to a matching.score() result, with a note when it's noticeable."""
    if not pts:
        return result
    result["score"] = max(0, min(100, result["score"] + pts))
    result["taste"] = pts
    if pts >= 2:
        result.setdefault("notes", []).append("like jobs you applied to")
    elif pts <= -2:
        result.setdefault("notes", []).append("like jobs you marked not a fit")
    return result


def maybe_bump(session: Session, profile: UserProfile) -> bool:
    """Bump the profile's version (so every job is rescored) when the user first has enough examples, and again after
    each TASTE_STEP new ones. Remembered in probe_cache "taste:<user>" (the count last used)."""
    if not profile.user_id:
        return False
    applied, disliked = examples(session, profile.user_id)
    n = len(applied) + len(disliked)
    if n < TASTE_MIN or len(applied) < MIN_APPLIED:
        return False
    key = f"taste:{profile.user_id}"
    row = session.get(ProbeCache, key)
    last = int(row.found) if row and (row.found or "").isdigit() else None
    if last is not None and n - last < TASTE_STEP:
        return False
    if row is None:
        session.add(ProbeCache(company_key=key, found=str(n), probed_at=utcnow()))
    else:
        row.found, row.probed_at = str(n), utcnow()
    profile.version = (profile.version or 0) + 1
    session.commit()
    log.info("User %d: %d applied / %d not-a-fit jobs, rescoring with them (version %d)",
             profile.user_id, len(applied), len(disliked), profile.version)
    return True
