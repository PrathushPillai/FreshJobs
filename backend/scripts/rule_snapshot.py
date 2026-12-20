"""Rule-change check: what the job rules (IT label, US place, visa wording, years, pay, scam flags) say about a fixed
sample of live jobs, under one version of the code; and the difference between two such snapshots.

Before a change to those rules goes live, deploy.sh runs the deployed code and the new code over the same jobs and
shows every job whose label would change, with examples, and stops when the change is big until the examples were
read (RULES_REVIEWED=1). Rule fixes kept bringing side effects found days later in the feed ("Software Engineer –
SOMES ... Maintenance & Engineering" hidden by a plant-manager rule, 2026-12-20); this shows them before.

Read-only: opens the database read-only and changes nothing.
    PYTHONPATH=<code> python scripts/rule_snapshot.py ids OUT.json [--newest 8000 --spread 4000]
    PYTHONPATH=<code> python scripts/rule_snapshot.py snap IDS.json OUT.json [--workers 3]
    python scripts/rule_snapshot.py diff OLD.json NEW.json [--examples 25] [--limit 40]
diff exits 3 when the IT label or the US place of more than --limit jobs would change (worth a look before deploying).
"""
import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from multiprocessing import Pool

FIELDS = ("it", "us", "places", "no_sponsor", "sponsors", "student", "years", "level", "flag", "pay")
GATED = ("it", "us")  # the two a wrong change hides real jobs or shows wrong ones in the feed


def _db():
    import os
    path = os.environ.get("RULECHECK_DB")  # a code tree outside the checkout has no .env to name the database
    if not path:
        from app.config import settings
        path = settings.database_url.split("///")[-1]
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)


def make_ids(out: str, newest: int, spread: int) -> None:
    """The newest open jobs plus an even spread over all open jobs, read index-only."""
    db = _db()
    new = [r[0] for r in db.execute(
        "select id from jobs indexed by ix_jobs_by_found_v2 where closed_at is null and is_repost = 0 "
        "order by first_seen_at desc limit ?", (newest,))]
    every = [r[0] for r in db.execute("select id from jobs indexed by ix_jobs_id_feed where closed_at is null")]
    step = max(1, len(every) // max(1, spread))
    ids = sorted(set(new) | set(every[::step]))
    json.dump(ids, open(out, "w"))
    print(f"{len(ids)} jobs ({len(new)} newest, {len(every[::step])} spread over {len(every)} open)")


def _rows(ids: list[int]) -> list[tuple]:
    db = _db()
    out = []
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        q = ("select j.id, j.title, j.location, j.remote, (select t.description from job_texts t where t.job_id = j.id) "
             "from jobs j where j.id in (%s)" % ",".join("?" * len(part)))
        out += db.execute(q, part).fetchall()
    return out


def _label(row: tuple) -> tuple:
    from app.pipeline.filters import foreign_region, is_us_location
    from app.pipeline.listing_quality import listing_flag
    from app.pipeline.locations import parse_locations
    from app.pipeline.normalize import clean_title, experience_level, experience_years, seniority
    from app.pipeline.pay import stated_pay
    from app.pipeline.sponsorship import find_no_sponsor_phrase, says_sponsors, student_visa_signal
    from app.pipeline.tech_roles import classify_job
    jid, title, location, remote, desc = row
    title, location, desc = clean_title(title or ""), location or "", desc or ""
    places = sorted({f"{p.city or ''}|{p.state or ''}|{p.country or ''}" for p in parse_locations(location)})
    if not places and (region := foreign_region(location)):
        places = [f"||{region}"]
    student = student_visa_signal(desc)
    no_sponsor = find_no_sponsor_phrase(desc) is not None or student == "excluded"
    years = experience_years(desc)
    pay = stated_pay(desc) if desc else None
    return jid, {
        "it": classify_job(title, desc), "us": bool(is_us_location(location, bool(remote))), "places": ";".join(places),
        "no_sponsor": no_sponsor, "sponsors": (not no_sponsor) and bool(says_sponsors(desc)), "student": student,
        "years": years, "level": experience_level(years, seniority(title)), "flag": listing_flag(title, desc),
        "pay": list(pay) if pay else None, "_t": title[:90], "_l": location[:70],
    }


def snap(ids_file: str, out: str, workers: int) -> None:
    rows = _rows(json.load(open(ids_file)))
    with Pool(workers) as pool:
        labels = dict(pool.map(_label, rows, chunksize=200))
    json.dump(labels, open(out, "w"))
    print(f"{len(labels)} jobs labelled")


def diff(old_file: str, new_file: str, examples: int, limit: int) -> int:
    old, new = json.load(open(old_file)), json.load(open(new_file))
    common = [k for k in new if k in old]
    moves: dict[str, Counter] = defaultdict(Counter)
    shown: dict[tuple, list] = defaultdict(list)
    for k in common:
        a, b = old[k], new[k]
        for f in FIELDS:
            if a.get(f) != b.get(f):
                key = (f, str(a.get(f))[:40], str(b.get(f))[:40])
                moves[f][key[1:]] += 1
                if len(shown[key]) < examples:
                    shown[key].append(f"  {k}: {b['_t']} | {b['_l']}")
    print(f"rule check: {len(common)} live jobs compared")
    if not moves:
        print("  no job's labels change")
        return 0
    for f in FIELDS:
        if not moves[f]:
            continue
        print(f"\n{f}: {sum(moves[f].values())} jobs change")
        for (a, b), n in moves[f].most_common():
            print(f" {a} -> {b}: {n}")
            for line in shown[(f, a, b)]:
                print(line)
    big = [f for f in GATED if sum(moves[f].values()) > limit]
    if big:
        print(f"\n!! the {' and '.join(big)} label of more than {limit} jobs would change: read the examples above")
        return 3
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ids"); a.add_argument("out"); a.add_argument("--newest", type=int, default=8000)
    a.add_argument("--spread", type=int, default=4000)
    b = sub.add_parser("snap"); b.add_argument("ids"); b.add_argument("out"); b.add_argument("--workers", type=int, default=3)
    c = sub.add_parser("diff"); c.add_argument("old"); c.add_argument("new"); c.add_argument("--examples", type=int, default=25)
    c.add_argument("--limit", type=int, default=40)
    args = ap.parse_args()
    if args.cmd == "ids":
        make_ids(args.out, args.newest, args.spread)
    elif args.cmd == "snap":
        snap(args.ids, args.out, args.workers)
    else:
        sys.exit(diff(args.old, args.new, args.examples, args.limit))


if __name__ == "__main__":
    main()
