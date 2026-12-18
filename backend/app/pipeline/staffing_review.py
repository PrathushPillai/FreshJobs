"""Staffing and consulting firms found by AI, a few boards a night (2026-12-14, the user: "automate the staffing
and store checks too"; "use AI wherever possible").

The user leaves out staffing and consulting firms (they don't hire for themselves). Rules alone can't tell them
apart: the name rule (`h1b.SERVICES_NAME`) and DOL labels called SSM Health, Magellan Health, Express the retailer
and West Virginia University staffing firms, while "Prelude Systems" or "Bravium" read like product companies.
So once a night this sends Groq's free gpt-oss-20b each board's name, up to `TITLES` open job titles and the
start of `DESCRIPTIONS` IT job descriptions, and asks: a staffing agency or consultancy placing people at client
companies, or an employer hiring for itself (strict JSON schema). Boards go busiest-in-the-feed first (most open
clearly-IT jobs), `PER_NIGHT` a night, each once (probe_cache `bai:<company id>` holds the verdict).

What it does with the answer:
  - a staffing agency, high confidence, and a sampled description itself talks of placing people at a client
    (`_PLACEMENT`: "our client", C2C, W2 contract, staff augmentation, end client...): the board is switched off and
    its open jobs closed, as the hand reviews did. Never a consultancy: consultancies write "our client" as a matter
    of course, and the first night switched off Accenture Federal, Avanade, GDIT and Kyndryl that way (undone);
  - staffing/consulting otherwise, and every consultancy: its jobs get the "Staffing firm"/"Consultancy" badge (`employer_kind`), which the
    More menu can hide; new jobs get it as they're saved (`label_for`, from `poller.apply_flags`);
  - an employer hiring for itself, high confidence: a staffing/consultancy badge its jobs carry from the name rule
    is cleared (Express, SSM Health), for its new jobs too.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.ai_guard import UNTRUSTED_RULE, clean_posting, is_steering, short_title
from app.config import settings
from app.models import Company, ProbeCache

log = logging.getLogger(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MODEL = "openai/gpt-oss-20b"
RUN_HOURS_UTC = range(5, 11)
PER_NIGHT = 100  # ~900 tokens each; the free tier's 200k tokens a day are shared with the AI title review
TITLES = 15
DESCRIPTIONS = 2
EXCERPT = 700
SPACING = 8
KEY = "bai:"
LAST = "staffingreview:last"

_PLACEMENT = re.compile(
    r"\bour (?:direct )?clients?\b|\b(?:for|with|at) (?:a|one of our|our|an?) (?:\w+ )?clients?\b|\bend[- ]client\b|"
    r"\bclient (?:is|are) (?:seeking|looking)\b|\bon behalf of (?:our|a|an) (?:\w+ )?client\b|\bc2c\b|"
    r"\bcorp[- ]to[- ]corp\b|\bw-?2 (?:only|contract)\b|\bstaff(?:ing)? augmentation\b|\bimplementation partner\b|"
    r"\bplacement (?:with|at|for)\b|\bclient (?:prefers|requirement|location|site|interview)s?\b|"
    r"\b(?:direct|prime) client\b", re.I)

PROMPT = """You classify employers for a job board that lists only jobs at companies hiring for themselves.
Given a company's name, some of its open job titles and the start of a few job descriptions, answer:
kind = "staffing" if it is a staffing/recruiting agency or contract-labor firm placing people at other companies;
"consulting" if it is an IT services or consulting firm whose staff mostly work on client projects or at client
sites (body shops, C2C/W2 contracting, staff augmentation, "implementation partners", Big-4 advisory);
"direct" if it hires for its own business (software and product companies, hospitals, banks, retailers,
manufacturers, universities, government) even if it sells services. Healthcare systems, schools and stores are
"direct". confidence = "high" only if the text makes it clear. evidence = a short quote or reason."""
PROMPT += "\n" + UNTRUSTED_RULE

SCHEMA = {"type": "object", "properties": {
    "kind": {"type": "string", "enum": ["staffing", "consulting", "direct"]},
    "confidence": {"type": "string", "enum": ["high", "low"]},
    "evidence": {"type": "string"}},
    "required": ["kind", "confidence", "evidence"], "additionalProperties": False}

_labels: dict[int, str] | None = None
_labels_at = 0.0


def label_for(session: Session, company_id: int | None) -> str | None:
    """The badge the AI review settled for a board: "staffing", "consultancy", "" (cleared) or None (not asked)."""
    global _labels, _labels_at
    if company_id is None:
        return None
    if _labels is None or time.monotonic() - _labels_at > 3600:
        out = {}
        for key, found in session.execute(text(
                "SELECT company_key, found FROM probe_cache WHERE company_key >= :lo AND company_key < :hi"),
                {"lo": KEY, "hi": KEY[:-1] + ";"}):
            label = _label(found or "")
            if label is not None:
                out[int(key[len(KEY):])] = label
        _labels, _labels_at = out, time.monotonic()
    return _labels.get(company_id)


def _label(found: str) -> str | None:
    kind, _, confidence = found.partition(":")
    if kind == "staffing":
        return "staffing"
    if kind == "consulting":
        return "consultancy"
    if kind == "direct" and confidence.startswith("high"):
        return ""
    return None


def _reset_cache() -> None:
    global _labels
    _labels = None


def candidates(session: Session, limit: int) -> list[int]:
    """Boards not asked yet, most open clearly-IT jobs first (ids index-only from ix_jobs_id_feed, then each
    board's id from ix_jobs_company_sync, whose entries carry the row id)."""
    from app.sources import ADAPTERS

    multi = {k for k, a in ADAPTERS.items() if getattr(a, "aggregator", False)} | {"yc"}
    enabled = {cid for cid, ats in session.execute(text("SELECT id, ats FROM companies WHERE enabled = 1"))
               if ats not in multi}
    asked = {int(r[0][len(KEY):]) for r in session.execute(text(
        "SELECT company_key FROM probe_cache WHERE company_key >= :lo AND company_key < :hi"),
        {"lo": KEY, "hi": KEY[:-1] + ";"})}
    it_ids = {r[0] for r in session.execute(text(
        "SELECT id FROM jobs INDEXED BY ix_jobs_id_feed WHERE closed_at IS NULL AND is_repost = 0 "
        "AND it_role IN ('tech', 'kept')"))}
    counts: dict[int, int] = {}
    for cid, rid in session.execute(text(
            "SELECT company_id, rowid FROM jobs INDEXED BY ix_jobs_company_sync WHERE closed_at IS NULL")):
        if rid in it_ids and cid in enabled and cid not in asked:
            counts[cid] = counts.get(cid, 0) + 1
    return sorted(counts, key=lambda c: -counts[c])[:limit]


def sample(session: Session, company_id: int) -> tuple[list[str], list[str]]:
    rows = session.execute(text(
        "SELECT title, it_role, described, id FROM jobs WHERE company_id = :c AND closed_at IS NULL LIMIT 200"),
        {"c": company_id}).all()
    titles = list(dict.fromkeys(r[0] for r in rows if r[0]))[:TITLES]
    ids = [r[3] for r in rows if r[1] in ("tech", "kept") and r[2]][:DESCRIPTIONS]
    texts = [d or "" for (d,) in session.execute(text(
        f"SELECT description FROM job_texts WHERE job_id IN ({','.join(map(str, ids))})"))] if ids else []
    return titles, texts


def ask(name: str, titles: list[str], texts: list[str], http=None) -> dict | None:
    titles = [short_title(t) for t in titles if not is_steering(t)]
    texts = [clean_posting(t)[0] for t in texts]
    user = (f"Company: {short_title(name)}\nJob titles: " + "; ".join(titles)
            + "".join(f"\n\nDescription {i + 1}: {t[:EXCERPT]}" for i, t in enumerate(texts)))
    body = {"model": MODEL, "reasoning_effort": "low", "include_reasoning": False,
            "response_format": {"type": "json_schema", "json_schema": {"name": "employer", "strict": True,
                                                                       "schema": SCHEMA}},
            "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": user}]}
    from app import ai_budget

    post = (http or httpx).post
    for _attempt in range(3):  # gpt-oss sometimes answers a structured request with a tool call (400)
        if not ai_budget.background_ok(MODEL):  # Groq's reserve is for people; the rest waits a night
            return None
        try:
            r = post(GROQ_URL, json=body, timeout=120, headers={"Authorization": f"Bearer {settings.groq_api_key}"})
        except httpx.HTTPError:
            return None
        ai_budget.note(MODEL, r, "staffing_review")
        if r.status_code == 400:
            continue
        if r.status_code != 200:
            return None
        try:
            out = json.loads(r.json()["choices"][0]["message"]["content"])
        except (KeyError, IndexError, ValueError, TypeError):
            return None
        return out if out.get("kind") in ("staffing", "consulting", "direct") else None
    return None


def _set_kind(session: Session, company_id: int, kind: str | None, only_from: tuple[str, ...] = ()) -> int:
    where = "" if not only_from else " AND employer_kind IN (" + ",".join(f"'{k}'" for k in only_from) + ")"
    n = session.execute(text(f"UPDATE jobs SET employer_kind = :k WHERE company_id = :c AND closed_at IS NULL{where}"),
                        {"k": kind or "", "c": company_id}).rowcount or 0
    session.commit()
    return n


def step(session: Session, now: datetime | None = None, http=None, sleep=time.sleep, force: bool = False,
         limit: int = PER_NIGHT, dry_run: bool = False) -> dict | str:
    from app.pipeline.copy_boards import close_open

    now = now or datetime.now(timezone.utc)
    if not settings.groq_api_key:
        return "no Groq key"
    marker = f"bai-run:{now.date().isoformat()}"
    if not force:
        if now.hour not in RUN_HOURS_UTC:
            return "not the hour"
        if session.get(ProbeCache, marker):
            return "done today"
        session.merge(ProbeCache(company_key=marker, probed_at=now, found="started"))
        session.commit()
    off, labelled, cleared, asked = [], 0, 0, 0
    report = []
    for i, cid in enumerate(candidates(session, limit)):
        c = session.get(Company, cid)
        titles, texts = sample(session, cid)
        answer = ask(c.name, titles, texts, http)
        if answer is None:
            break  # the model can't be reached or the quota is used: tomorrow
        asked += 1
        kind, high = answer["kind"], answer["confidence"] == "high"
        placing = any(_PLACEMENT.search(t[:4000]) for t in texts)
        report.append((cid, c.name, kind, answer["confidence"], placing, answer.get("evidence", "")[:120]))
        if not dry_run:
            if kind == "staffing" and high and placing:
                c.enabled = False
                c.last_status = f"switched off: the AI review found a {kind} firm placing people at clients"[:300]
                close_open(session, cid, f"its board was switched off: a {kind} firm (AI review)", now)
                off.append((cid, c.name, kind))
                log.info("staffing review: %s (%s) switched off as a %s firm", c.name, cid, kind)
            elif kind in ("staffing", "consulting"):
                labelled += _set_kind(session, cid, "staffing" if kind == "staffing" else "consultancy")
            elif high:
                cleared += _set_kind(session, cid, "", only_from=("staffing", "consultancy"))
            session.merge(ProbeCache(company_key=f"{KEY}{cid}", probed_at=now,
                                     found=f"{kind}:{answer['confidence']}{':placing' if placing else ''}"))
            session.commit()
        if i + 1 < limit:
            sleep(SPACING)
    summary = f"asked {asked}: {len(off)} switched off, {labelled} jobs badged, {cleared} badges cleared"
    if not dry_run:
        session.merge(ProbeCache(company_key=marker, probed_at=datetime.now(timezone.utc), found=summary[:200]))
        session.merge(ProbeCache(company_key=LAST, probed_at=datetime.now(timezone.utc), found=summary[:200]))
        session.commit()
        _reset_cache()
    return {"asked": asked, "switched_off": off, "labelled_jobs": labelled, "cleared_jobs": cleared,
            "report": report, "summary": summary}


def main() -> None:
    import argparse

    from app.db import SessionLocal

    ap = argparse.ArgumentParser(description="AI review: staffing and consulting firms among the boards")
    ap.add_argument("--dry-run", action="store_true", help="ask the model, change nothing")
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args()
    with SessionLocal() as s:
        out = step(s, force=True, limit=args.limit, dry_run=args.dry_run)
        if isinstance(out, str):
            print(out)
            return
        for row in out["report"]:
            print(row)
        print(out["summary"])


if __name__ == "__main__":
    main()
