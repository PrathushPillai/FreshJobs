"""Fill the posting's stated pay on jobs saved before pay was read (2026-12-14).

  --ashby   one list request per enabled Ashby board (with includeCompensation), pay set on its open jobs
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
from app.pipeline.pay import stated_pay
from app.sources.ashby import ashby_pay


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


async def ashby(dry_run: bool) -> None:
    with SessionLocal() as s:
        boards = s.execute(text("select id, slug from companies where ats = 'ashby' and enabled = 1")).all()
    print(f"{len(boards)} Ashby boards")
    set_jobs = 0
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "FreshJobsBot/1.0"}) as client:
        for n, (cid, slug) in enumerate(boards, 1):
            try:
                r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
                                     params={"includeCompensation": "true"})
                r.raise_for_status()
                jobs = r.json().get("jobs") or []
            except Exception as e:  # noqa: BLE001
                print("skip", slug, type(e).__name__)
                continue
            rows = []
            for j in jobs:
                pay = ashby_pay(j.get("compensation"))
                if pay.get("pay_min") is not None:
                    rows.append({**pay, "cid": cid, "ext": j["id"]})
            if rows and not dry_run:
                with SessionLocal() as s:
                    _write(s, "update jobs set pay_min = :pay_min, pay_max = :pay_max, pay_period = :pay_period,"
                              " pay_currency = :pay_currency, pay_source = 'ats' where company_id = :cid"
                              " and external_id = :ext and closed_at is null", rows)
            set_jobs += len(rows)
            if n % 100 == 0:
                print(f"{n} boards, {set_jobs} jobs with pay", flush=True)
            await asyncio.sleep(0.2)
    print(f"done: {set_jobs} jobs with pay from {len(boards)} boards")


def from_text(dry_run: bool, batch: int = 2000) -> None:
    last, found, read = 0, 0, 0
    while True:
        with SessionLocal() as s:
            rows = s.execute(text(
                "select id, description from jobs where id > :last and closed_at is null and pay_source is null"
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
                    ups.append({"id": jid, "lo": lo, "hi": hi, "p": period})
            found += len(ups)
            if ups and not dry_run:
                _write(s, "update jobs set pay_min = :lo, pay_max = :hi, pay_period = :p, pay_currency = 'USD',"
                          " pay_source = 'text' where id = :id", ups)
        if read % 50000 < batch:
            print(f"read {read}, pay found {found} (id {last})", flush=True)
    print(f"done: read {read}, pay found {found}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--ashby", action="store_true")
    ap.add_argument("--text", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.ashby:
        asyncio.run(ashby(a.dry_run))
    if a.text:
        from_text(a.dry_run)
