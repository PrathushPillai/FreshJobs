"""Fill the posting's stated pay on jobs saved before pay was read (2026-12-14).

  --ashby   one list request per enabled Ashby board (with includeCompensation), pay set on its open jobs
  --greenhouse  the same for Greenhouse (pay_transparency=true), paced 0.3 s apart (it shares the fast lane's limit)
  --text    open IT jobs with a description and no pay: the pay the description states (pipeline/pay.stated_pay),
            read in id order in batches (reads descriptions, so run it at a quiet hour)

Writes only rows whose pay changes; retries "database is locked".
"""
from __future__ import annotations

import argparse
import asyncio
import time

import httpx
from sqlalchemy import text

from app.db import SessionLocal
from app.pipeline.pay import per_year, stated_pay
from app.sources.ashby import ashby_pay
from app.sources.greenhouse import greenhouse_pay

PLATFORMS = {
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{slug}", {"includeCompensation": "true"},
              lambda j: ashby_pay(j.get("compensation")), 0.2),
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", {"pay_transparency": "true"},
                   lambda j: greenhouse_pay(j.get("pay_input_ranges")), 0.3),
}


def _write(session, sql: str, rows: list[dict]) -> None:
    for attempt in range(10):
        try:
            for r in rows:
                session.execute(text(sql), r)
            session.commit()
            return
        except Exception as e:  # noqa: BLE001
            session.rollback()
            if "locked" not in str(e) or attempt == 9:
                raise
            time.sleep(5 * (attempt + 1))


async def from_api(ats: str, dry_run: bool) -> None:
    url, params, read, pause = PLATFORMS[ats]
    with SessionLocal() as s:
        boards = s.execute(text("select id, slug from companies where ats = :a and enabled = 1"), {"a": ats}).all()
    print(f"{len(boards)} {ats} boards")
    set_jobs = 0
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "FreshJobsBot/1.0"}) as client:
        for n, (cid, slug) in enumerate(boards, 1):
            try:
                r = await client.get(url.format(slug=slug), params=params)
                r.raise_for_status()
                jobs = r.json().get("jobs") or []
            except Exception as e:  # noqa: BLE001
                print("skip", slug, type(e).__name__)
                continue
            rows = []
            for j in jobs:
                pay = read(j)
                if pay.get("pay_min") is not None:
                    rows.append({**pay, "cid": cid, "ext": str(j["id"]),
                                 "py": per_year(pay["pay_min"], pay.get("pay_max"), pay.get("pay_period"),
                                                 pay.get("pay_currency"))})
            if rows and not dry_run:
                with SessionLocal() as s:
                    _write(s, "update jobs set pay_min = :pay_min, pay_max = :pay_max, pay_period = :pay_period,"
                              " pay_currency = :pay_currency, pay_source = 'ats', pay_year = :py where company_id = :cid"
                              " and external_id = :ext and closed_at is null", rows)
            set_jobs += len(rows)
            if n % 100 == 0:
                print(f"{n} boards, {set_jobs} jobs with pay", flush=True)
            await asyncio.sleep(pause)
    print(f"done: {set_jobs} jobs with pay from {len(boards)} boards")


def from_text(dry_run: bool, batch: int = 2000) -> None:
    last, found, read = 0, 0, 0
    while True:
        with SessionLocal() as s:
            rows = s.execute(text(
                "select id, (SELECT t.description FROM job_texts t WHERE t.job_id = jobs.id) from jobs where id > :last and closed_at is null and pay_year is null and pay_source is not 'ats'"
                " and it_role in ('tech', 'edge', 'kept') and described = 1 order by id limit :n"),
                {"last": last, "n": batch}).all()
            if not rows:
                break
            last = rows[-1][0]
            read += len(rows)
            ups = []
            for jid, desc in rows:
                if got := stated_pay(desc):
                    lo, hi, period = got
                    ups.append({"id": jid, "lo": lo, "hi": hi, "p": period, "py": per_year(lo, hi, period)})
            found += len(ups)
            if ups and not dry_run:
                _write(s, "update jobs set pay_min = :lo, pay_max = :hi, pay_period = :p, pay_currency = 'USD',"
                          " pay_source = 'text', pay_year = :py where id = :id", ups)
        if read % 50000 < batch:
            print(f"read {read}, pay found {found} (id {last})", flush=True)
    print(f"done: read {read}, pay found {found}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--ashby", action="store_true")
    ap.add_argument("--greenhouse", action="store_true")
    ap.add_argument("--text", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    for ats in ("ashby", "greenhouse"):
        if getattr(a, ats):
            asyncio.run(from_api(ats, a.dry_run))
    if a.text:
        from_text(a.dry_run)
