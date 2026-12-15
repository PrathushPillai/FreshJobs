"""One-off (2026-12-12): re-place jobs filed under Washington, DC that are in Washington state.

Until locations._washington_is_the_state, "Renton, Washington, United States" was read as a city with no state plus
Washington, DC, so 18,066 open jobs in Washington state (7,113 of them IT) showed under DC in the location filters,
and dedupe.same_posting took any two such cities for one place. Every misread job got a Washington, DC place, so
only those jobs are read: their ids from ix_job_locations_place_job, then (id, location) from the job row (the
description isn't touched). A job whose places come out different is given the new ones.

Run on the server: PYTHONPATH=. .venv/bin/python scripts/fix_washington_places.py [--apply]. A dry run by default.
Safe beside the running backend: batches of 200, each its own short transaction, retried while the database is locked.
"""

import sys
import time
from collections import Counter

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.db import SessionLocal
from app.pipeline.locations import parse_locations


def changes(session) -> list[tuple[int, list[tuple], list[tuple]]]:
    """(job id, places saved, places now) for jobs with a Washington, DC place whose places would change."""
    ids = [r[0] for r in session.execute(text(
        "SELECT job_id FROM job_locations INDEXED BY ix_job_locations_place_job "
        "WHERE country = 'United States' AND state = 'DC' AND city = 'Washington'"))]
    out = []
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        params = {f"i{n}": v for n, v in enumerate(chunk)}
        marks = ",".join(f":i{n}" for n in range(len(chunk)))
        saved: dict[int, list] = {}
        for jid, city, state, country in session.execute(text(
                f"SELECT job_id, city, state, country FROM job_locations WHERE job_id IN ({marks}) ORDER BY id"), params):
            saved.setdefault(jid, []).append((city, state, country))
        for jid, location in session.execute(text(f"SELECT id, location FROM jobs WHERE id IN ({marks})"), params):
            now = [(p.city, p.state, p.country) for p in parse_locations(location or "")]
            if sorted(now, key=str) != sorted(saved.get(jid, []), key=str):
                out.append((jid, saved.get(jid, []), now))
    return out


def _write(fn) -> None:
    for attempt in range(10):
        try:
            with SessionLocal() as session:
                fn(session)
                session.commit()
            return
        except OperationalError as e:
            if "locked" not in str(e) or attempt == 9:
                raise
            time.sleep(2 * (attempt + 1))


def apply(found, write=_write) -> None:
    for i in range(0, len(found), 200):
        batch = found[i:i + 200]

        def save(session, batch=batch):
            for jid, _, now in batch:
                session.execute(text("DELETE FROM job_locations WHERE job_id = :j"), {"j": jid})
                for city, state, country in now:
                    session.execute(text("INSERT INTO job_locations (job_id, city, state, country) "
                                         "VALUES (:j, :c, :s, :n)"), {"j": jid, "c": city, "s": state, "n": country})
        write(save)


def main(do_apply: bool) -> None:
    with SessionLocal() as session:
        found = changes(session)
    still_dc = sum(1 for _, _, now in found if ("Washington", "DC", "United States") in now)
    print(f"{len(found):,} jobs with a Washington, DC place get new places ({len(found) - still_dc:,} leave DC)")
    print("most common new places:", Counter(p for _, _, now in found for p in now).most_common(10))
    for jid, old, now in found[:15]:
        print(f"  job {jid}: {old} -> {now}")
    if not do_apply:
        print("dry run: nothing saved")
        return
    apply(found)
    print(f"saved new places for {len(found):,} jobs")


if __name__ == "__main__":
    main("--apply" in sys.argv)
