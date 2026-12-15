"""One-off (2026-12-13): re-place jobs whose country code was in brackets ("Tel Aviv (IL)", "Munich (DE)").

Until locations.bracket_codes, "City (XX)" was read as the US state XX, so jobs in Israel, Germany, Canada, India...
showed in the US feed. Every misread job got a US place whose city is a well-known city abroad, so only those jobs are
read: US places in job_locations (index-only) whose city is in filters.FOREIGN_CITIES or NEVER_US, then (id,
location, remote) from the job row. A job whose places or US eligibility come out different is saved with the new ones.

    PYTHONPATH=. .venv/bin/python scripts/fix_bracket_places.py [--apply]     (a dry run by default)

Safe beside the running backend: batches of 200, each its own short transaction, retried while the database is locked.
"""

import sys
from collections import Counter

from sqlalchemy import text

from app.db import SessionLocal
from app.pipeline.filters import FOREIGN_CITIES, NEVER_US, is_us_location
from app.pipeline.locations import parse_locations
from scripts.fix_washington_places import _write


def foreign_city_names() -> set[str]:
    names = set(NEVER_US)
    for _, cities in FOREIGN_CITIES.values():
        names.update(cities)
    return {n.lower() for n in names}


def changes(session) -> list[tuple[int, list, list, bool, bool]]:
    """(job id, places saved, places now, us_eligible saved, us_eligible now) for jobs that change."""
    names = foreign_city_names()
    ids = sorted({jid for jid, city in session.execute(text(
        "SELECT job_id, city FROM job_locations INDEXED BY ix_job_locations_place_job WHERE country = 'United States'"))
        if (city or "").lower() in names})
    out = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        params = {f"i{n}": v for n, v in enumerate(chunk)}
        marks = ",".join(f":i{n}" for n in range(len(chunk)))
        saved: dict[int, list] = {}
        for jid, city, state, country in session.execute(text(
                f"SELECT job_id, city, state, country FROM job_locations WHERE job_id IN ({marks}) ORDER BY id"), params):
            saved.setdefault(jid, []).append((city, state, country))
        for jid, location, remote, us in session.execute(text(
                f"SELECT id, location, remote, us_eligible FROM jobs WHERE id IN ({marks})"), params):
            if "(" not in (location or ""):
                continue
            now = [(p.city, p.state, p.country) for p in parse_locations(location or "")]
            us_now = is_us_location(location or "", bool(remote))
            if sorted(now, key=str) != sorted(saved.get(jid, []), key=str) or bool(us) != us_now:
                out.append((jid, saved.get(jid, []), now, bool(us), us_now))
    return out


def apply(found) -> None:
    for i in range(0, len(found), 200):
        batch = found[i:i + 200]

        def save(session, batch=batch):
            for jid, _, now, _, us_now in batch:
                session.execute(text("DELETE FROM job_locations WHERE job_id = :j"), {"j": jid})
                for city, state, country in now:
                    session.execute(text("INSERT INTO job_locations (job_id, city, state, country) "
                                         "VALUES (:j, :c, :s, :n)"), {"j": jid, "c": city, "s": state, "n": country})
                session.execute(text("UPDATE jobs SET us_eligible = :u WHERE id = :j"), {"u": us_now, "j": jid})
        _write(save)


def main(do_apply: bool) -> None:
    with SessionLocal() as session:
        found = changes(session)
    left = sum(1 for *_, was, now in found if was and not now)
    print(f"{len(found):,} jobs get new places; {left:,} leave the US feed")
    print("most common new places:", Counter(p for _, _, now, _, _ in found for p in now).most_common(10))
    for jid, old, now, was, us in found[:15]:
        print(f"  job {jid}: {old} -> {now} (US {was} -> {us})")
    if not do_apply:
        print("dry run: nothing saved")
        return
    apply(found)
    print(f"saved {len(found):,} jobs")


if __name__ == "__main__":
    main("--apply" in sys.argv)
