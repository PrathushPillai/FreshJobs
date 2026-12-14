"""One-off (2026-12-14): put back in the US feed open jobs a place re-check moved abroad by mistake.

`locations.COUNTRIES` briefly listed Jamaica and Bolivia, and `fix_us_places.py` then took "Jamaica, NY" (Queens)
and "Bolivia, NC" out of the US feed. This reads open non-US jobs whose location names one of `--words`, and those
the current rules call US get us_eligible back and their places re-parsed.

PYTHONPATH=. .venv/bin/python scripts/restore_us_places.py --words jamaica,bolivia [--dry-run]
PYTHONPATH=. .venv/bin/python scripts/restore_us_places.py --country-first [--dry-run]   # after the
    town-before-state rule (locations._state_follows): "Mexico, MO", "Poland, OH", "Peru, Indiana 46970"
"""

import argparse
import time

from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from app.db import SessionLocal
from app.models import Job, JobLocation
from app.pipeline.filters import is_us_location
from app.pipeline.locations import COUNTRIES, parse_locations


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--words", default="", help="comma-separated words the location must contain")
    ap.add_argument("--country-first", action="store_true",
                    help="locations whose first part is a country's name ('Mexico, MO', 'Poland, OH')")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    words = [w.strip().lower() for w in args.words.split(",") if w.strip()]
    with SessionLocal() as session:
        top = session.execute(text("SELECT max(id) FROM jobs")).scalar() or 0
    back: list[int] = []
    for lo in range(0, top + 1, 50_000):
        with SessionLocal() as session:
            rows = session.execute(text(
                "SELECT id, location, remote FROM jobs WHERE id >= :lo AND id < :hi AND closed_at IS NULL "
                "AND us_eligible = 0"), {"lo": lo, "hi": lo + 50_000}).all()
        for jid, location, remote in rows:
            low = (location or "").lower()
            first = low.split(",")[0].strip()
            hit = any(w in low for w in words) or (args.country_first and first in COUNTRIES and "," in low and "|" not in low)
            if hit and is_us_location(location or "", bool(remote)):
                back.append(jid)
                print("  back in the US:", location, flush=True)
    if args.dry_run:
        print(f"dry run: {len(back)} jobs would return")
        return
    for i in range(0, len(back), 200):
        batch = back[i:i + 200]
        for attempt in range(10):
            try:
                with SessionLocal() as session:
                    for job in session.scalars(select(Job).where(Job.id.in_(batch))):
                        job.us_eligible = True
                        job.places = [JobLocation(city=p.city, state=p.state, country=p.country)
                                      for p in parse_locations(job.location)]
                    session.commit()
                break
            except OperationalError as e:
                if "locked" not in str(e) or attempt == 9:
                    raise
                time.sleep(2 * (attempt + 1))
    print(f"saved: {len(back)} jobs back in the US feed")


if __name__ == "__main__":
    main()
