"""New boards reviewed by rule after their first scan (2026-12-14, the user: "I don't want to test every week the
same thing... teach the data to behave").

Discovery, the board lists, Common Crawl and the E-Verify passes add boards only when one list request shows a
US clearly-IT job (`board_lists.vet`). But a hand review of each batch kept switching off the same kinds of board
(2026-12-11: 103 of 236; 12-12: 18 of 100; 12-13: 119 of 273; 12-14: 18 of 35):
  - no US IT job once the whole board was read with today's rules: hospitals whose only "IT" title was a medical
    coder, iCIMS language/region portals abroad, a fruit-bouquet chain's "Fruit Expert";
  - almost all of it not IT (Chipotle's site, 13 IT of 7,045 US jobs) and staffing firms, still left to a person.
So once a board has finished its first scan (`poll_count` >= 1, last fetch good) this checks it once with the
saved jobs (`it_role` from `tech_roles`, `us_eligible`, `employer_kind`) and switches it off, its open jobs closed,
when `verdict` finds no clearly-IT job in the US among them (the bulk of the hand reviews' switch-offs; the other
kinds turned out unsafe as rules, see `verdict`). Each board is checked once (probe_cache `review:<id>`); boards older than
the watermark (`boardreview:from`, the highest id when this first ran) are left alone, as are aggregators. What it
switched off is summed up in `boardreview:last`, which health shows. Copies of a tracked board are
`copy_boards`' job, code names `source_names`'.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.models import Company, ProbeCache

log = logging.getLogger(__name__)

MAX_PER_RUN = 100
STATUS = "switched off: the automatic review after its first scan ({reason})"
DETAIL = "its board was switched off by the automatic review ({reason})"
FROM = "boardreview:from"
LAST = "boardreview:last"
KEY = "review:"


def verdict(counts: list[tuple[bool, str | None, bool, int]]) -> str | None:
    """Why a board should go, from (us_eligible, it_role, has a place, open jobs) groups; None to keep it.

    One rule: no clearly-IT job ("tech", or "kept" by a person) in the US or with no place stated. Tried and left
    out on the server's last 2,222 boards (2026-12-14): the staffing/consultancy label (`employer_kind`) would have
    switched off SSM Health, Magellan Health, Express the retailer and West Virginia University; "no US jobs" caught
    Taleo boards whose jobs carry no place (Lawrence Berkeley Lab); an IT-share rule would drop real IT jobs (FedEx's
    19 among 1,984 store and driver jobs), which the IT-only rule never does. Non-IT jobs are hidden anyway."""
    total = sum(n for *_, n in counts)
    if not total:
        return None  # nothing open: an empty board may post an IT job tomorrow
    it = sum(n for us, role, placed, n in counts if role in ("tech", "kept") and (us or not placed))
    return None if it else "no US IT job"


def _counts(session: Session, company_id: int) -> list[tuple]:
    return [tuple(r) for r in session.execute(text(
        "SELECT us_eligible, it_role, coalesce(location, '') != '', count(*) FROM jobs INDEXED BY ix_jobs_company_sync "
        "WHERE company_id = :c AND closed_at IS NULL GROUP BY 1, 2, 3"), {"c": company_id})]


def due(session: Session) -> list[Company]:
    from app.sources import ADAPTERS

    mark = session.get(ProbeCache, FROM)
    if mark is None:  # first run: only boards added from now on
        top = session.execute(select(func.max(Company.id))).scalar() or 0
        session.merge(ProbeCache(company_key=FROM, probed_at=datetime.now(timezone.utc), found=str(top)))
        session.commit()
        return []
    start = int(mark.found or 0)
    reviewed = {int(r[0][len(KEY):]) for r in session.execute(text(
        "SELECT company_key FROM probe_cache WHERE company_key >= :lo AND company_key < :hi"),
        {"lo": KEY, "hi": KEY[:-1] + ";"})}
    rows = session.scalars(select(Company).where(Company.id > start, Company.enabled.is_(True),
                                                 Company.poll_count >= 1, Company.fail_streak == 0)
                           .order_by(Company.id)).all()
    # YC startups are software companies whatever they list today; aggregators list other employers' jobs
    return [c for c in rows if c.id not in reviewed and c.ats != "yc"
            and not getattr(ADAPTERS.get(c.ats), "aggregator", False)]


def step(session: Session, now: datetime | None = None, dry_run: bool = False) -> dict:
    from app.pipeline.copy_boards import close_open

    now = now or datetime.now(timezone.utc)
    off, kept = [], 0
    for c in due(session)[:MAX_PER_RUN]:
        reason = verdict(_counts(session, c.id))
        if reason is None:
            kept += 1
        else:
            off.append((c.id, c.name, reason))
        if dry_run:
            continue
        if reason:
            c.enabled = False
            c.last_status = STATUS.format(reason=reason)[:300]
            close_open(session, c.id, DETAIL.format(reason=reason), now)
            log.info("board review: %s (%s/%s) switched off: %s", c.name, c.ats, c.slug, reason)
        session.merge(ProbeCache(company_key=f"{KEY}{c.id}", probed_at=now, found=reason or "kept"))
        session.commit()
    if off or kept:
        summary = (f"{len(off)} of {len(off) + kept} new boards switched off"
                   + (": " + "; ".join(f"{name} ({reason})" for _, name, reason in off[:3]) if off else ""))
        if not dry_run:
            session.merge(ProbeCache(company_key=LAST, probed_at=now, found=summary[:200]))
            session.commit()
    return {"switched_off": off, "kept": kept}


def main() -> None:
    import argparse

    from app.db import SessionLocal

    ap = argparse.ArgumentParser(description="Review new boards after their first scan")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--from-id", type=int, help="set the watermark: review boards with a higher id")
    args = ap.parse_args()
    with SessionLocal() as s:
        if args.from_id is not None:
            s.merge(ProbeCache(company_key=FROM, probed_at=datetime.now(timezone.utc), found=str(args.from_id)))
            s.commit()
        out = step(s, dry_run=args.dry_run)
        for cid, name, reason in out["switched_off"]:
            print(f"{'would switch off' if args.dry_run else 'switched off'} {cid} {name}: {reason}")
        print("kept", out["kept"])


if __name__ == "__main__":
    main()
