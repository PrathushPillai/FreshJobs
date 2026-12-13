"""AI second opinion on job titles the rules call non-IT (2026-12-13, the user's "use AI wherever possible").

`tech_roles` labels titles by hand-written rules, lopsided on purpose: a job is hidden ("other") only when its title
is clearly not IT. A one-off AI review of the 5,600 most common titles (Groq's free gpt-oss-20b) found IT jobs the
rules hid ("IT Security Specialist" hit the security-guard rule, "Deskside Support", "PC Technician"), which became
rules. New wordings keep coming, so once a night this asks the same model about the distinct titles of the last
day's new jobs that the rules hid although the title carries an IT-looking word (`_ITISH`), and keeps ("edge") the
ones it calls IT. It only ever shows jobs, never hides one (the user's concern is losing a real IT job), and a title
a rule names as not IT (`tech_roles._NOT_TECH`: "Security Officer", which the model called IT) is never asked.

Answers are remembered per title in probe_cache (`ait:<title>`: "it" / "no"), so a title is asked once and later
jobs with a title the model called IT are kept as they are saved (`rescued`, from `poller.apply_flags`).
Free-tier limits: `DAILY_TITLES` titles a night, `BATCH` per request (~1,500 tokens), `SPACING` seconds apart.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.models import ProbeCache

log = logging.getLogger(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MODEL = "openai/gpt-oss-20b"  # the visa reader uses gpt-oss-120b's daily tokens; each model has its own
RUN_HOURS_UTC = range(4, 10)  # 11 PM to 5 AM Eastern
DAILY_TITLES = 1200
BATCH = 80
SPACING = 10
KEY = "ait:"

_ITISH = re.compile(r"\b(engineer\w*|developer|analyst|data|software|systems?|network|cloud|cyber|security|it|"
                    r"technical|technology|digital|database|devops|programmer|architect|ai|ml|machine learning|"
                    r"automation|application|platform|web|computer|informatics|technician|specialist|admin\w*|"
                    r"support|integration|erp|sap|salesforce|crm|bi|analytics|scientist|quantitative|product)\b", re.I)

PROMPT = """You label job titles for a job board for people looking for IT jobs in the US.
IT means software, data, AI/ML, IT infrastructure/support, cybersecurity, cloud, networks, databases, QA/test of
software, ERP/CRM systems, technical product or program roles over software, and hardware/embedded/electronics
engineering for computing. NOT IT: healthcare (nurses, techs, coders of medical records), trades and maintenance,
retail, food, drivers, warehouse, security guards, sales (unless a solutions/sales engineer), finance/accounting
analysts, HR, legal, mechanical/civil/chemical engineering, manufacturing techs, gig/annotation/AI-training work.
For each numbered title answer it=true if it is clearly or probably an IT job, else false."""

SCHEMA = {"type": "object", "properties": {"items": {"type": "array", "items": {
    "type": "object", "properties": {"i": {"type": "integer"}, "it": {"type": "boolean"}},
    "required": ["i", "it"], "additionalProperties": False}}},
    "required": ["items"], "additionalProperties": False}

_rescued: set[str] | None = None
_rescued_at = 0.0


def norm(title: str) -> str:
    return " ".join((title or "").lower().split())[:190]


def rescued(session: Session, title: str) -> bool:
    """Whether the model called this title IT (cached in the process, reloaded hourly)."""
    global _rescued, _rescued_at
    if _rescued is None or time.monotonic() - _rescued_at > 3600:
        rows = session.execute(text("SELECT company_key FROM probe_cache WHERE company_key >= :lo AND "
                                    "company_key < :hi AND found = 'it'"), {"lo": KEY, "hi": KEY[:-1] + ";"}).all()
        _rescued, _rescued_at = {r[0][len(KEY):] for r in rows}, time.monotonic()
    return norm(title) in _rescued


def _reset_cache() -> None:
    global _rescued
    _rescued = None


def candidates(session: Session, now: datetime, limit: int = DAILY_TITLES) -> dict[str, list[int]]:
    """Distinct titles (most jobs first) of the last day's new open US jobs labelled "other" that carry an IT-looking
    word, no rule names as non-IT, and the model wasn't asked about: {title: [job ids]}."""
    from app.pipeline.tech_roles import _NOT_TECH

    since = (now - timedelta(hours=26)).strftime("%Y-%m-%d %H:%M:%S")
    groups: dict[str, list[int]] = {}
    for jid, title in session.execute(text(
            "SELECT id, title FROM jobs INDEXED BY ix_jobs_by_found_v2 WHERE closed_at IS NULL AND is_repost = 0 "
            "AND first_seen_at >= :since AND it_role = 'other' AND us_eligible = 1"), {"since": since}):
        t = (title or "").strip()
        if t and _ITISH.search(t) and not _NOT_TECH.search(t):
            groups.setdefault(t, []).append(jid)
    out: dict[str, list[int]] = {}
    for t in sorted(groups, key=lambda t: -len(groups[t])):
        if session.get(ProbeCache, KEY + norm(t)) is None:
            out[t] = groups[t]
            if len(out) >= limit:
                break
    return out


def ask(titles: list[str], http=None) -> dict[int, bool]:
    """{index: is IT} for the numbered titles; {} when the model can't be reached (tried again tomorrow)."""
    body = {"model": MODEL, "reasoning_effort": "low", "include_reasoning": False,
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "labels", "strict": True, "schema": SCHEMA}},
            "messages": [{"role": "system", "content": PROMPT},
                         {"role": "user", "content": "\n".join(f"{i}. {t}" for i, t in enumerate(titles))}]}
    post = (http or httpx).post
    for _attempt in range(3):  # gpt-oss sometimes answers a structured request with a tool call (400)
        try:
            r = post(GROQ_URL, json=body, timeout=120, headers={"Authorization": f"Bearer {settings.groq_api_key}"})
        except httpx.HTTPError:
            return {}
        if r.status_code == 400:
            continue
        if r.status_code != 200:
            return {}
        try:
            items = json.loads(r.json()["choices"][0]["message"]["content"])["items"]
        except (KeyError, IndexError, ValueError, TypeError):
            return {}
        return {x["i"]: bool(x["it"]) for x in items if isinstance(x, dict) and isinstance(x.get("i"), int)}
    return {}


def step(session: Session, now: datetime | None = None, http=None, sleep=time.sleep) -> dict | str:
    """The nightly run (the hourly upkeep calls it every hour)."""
    now = now or datetime.now(timezone.utc)
    if not settings.groq_api_key:
        return "no Groq key"
    if now.hour not in RUN_HOURS_UTC:
        return "not in the night window"
    marker = f"ait-run:{now.date().isoformat()}"
    if session.get(ProbeCache, marker):
        return "done today"
    session.merge(ProbeCache(company_key=marker, probed_at=now, found="started"))
    session.commit()
    todo = candidates(session, now)
    titles = list(todo)
    asked = kept = jobs = 0
    for start in range(0, len(titles), BATCH):
        chunk = titles[start:start + BATCH]
        answers = ask(chunk, http)
        if not answers:
            break
        for i, is_it in answers.items():
            if not 0 <= i < len(chunk):
                continue
            t = chunk[i]
            session.merge(ProbeCache(company_key=KEY + norm(t), probed_at=now, found="it" if is_it else "no"))
            asked += 1
            if is_it:
                kept += 1
                ids = todo[t]
                jobs += session.execute(text(
                    f"UPDATE jobs SET it_role = 'edge' WHERE it_role = 'other' AND id IN ({','.join(map(str, ids))})"
                )).rowcount or 0
        session.commit()
        if start + BATCH < len(titles):
            sleep(SPACING)
    session.merge(ProbeCache(company_key=marker, probed_at=datetime.now(timezone.utc),
                             found=f"asked:{asked} it:{kept} jobs:{jobs}"))
    session.commit()
    _reset_cache()
    log.info("AI title review: %d titles asked, %d called IT, %d jobs kept", asked, kept, jobs)
    return {"candidates": len(titles), "asked": asked, "called_it": kept, "jobs_kept": jobs}
