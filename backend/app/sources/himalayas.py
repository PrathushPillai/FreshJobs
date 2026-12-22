"""Himalayas remote-job board (aggregator, no key), 2026-12-21.

`GET https://himalayas.app/jobs/api/search?country=US&sort=recent&page=N`: remote jobs open to people in the US,
20 a page, newest first (61,572 that day), each with its description (HTML), company, seniority, location
restrictions, pay, published and expiry times, and `applicationLink`.

Terms (himalayas.app/terms, cl. 30A and 113): the public API may be used in line with its documentation and rate
limits, to show jobs on sites we operate; the `applicationLink` is used unchanged, expired jobs are removed,
Himalayas is credited (the job panel's source links to it), and the jobs are never passed on to other job
boards or feeds. robots.txt doesn't block /jobs/api. Responses are cached about an hour, so we ask hourly.

IT only: titles `tech_roles.classify` calls "other" are left out. Some employers here reach us no other way
(their Workday boards refuse us).
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob

API = "https://himalayas.app/jobs/api/search"
PAGES_PER_POLL = 15       # 300 newest jobs; stops early at a page with nothing new
FIRST_SCAN_PAGES = 40
PAGE_DELAY = 1.0
_PERIODS = {"annual": "year", "yearly": "year", "year": "year", "monthly": "month", "month": "month",
            "weekly": "week", "daily": "day", "hourly": "hour", "hour": "hour"}


def _when(value) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _money(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def from_api(j: dict) -> NormalizedJob | None:
    if not isinstance(j, dict) or not (j.get("title") or "").strip() or not j.get("guid"):
        return None
    places = [p for p in (j.get("locationRestrictions") or []) if isinstance(p, str)]
    if places and "United States" not in places:
        return None  # restricted to other countries
    job = NormalizedJob(
        external_id=str(j["guid"]).rsplit("himalayas.app", 1)[-1],
        title=j["title"].strip(),
        url=j.get("applicationLink") or j["guid"],  # unchanged, as the terms ask
        locations=["United States"],
        remote=True,
        description=html_to_text(j.get("description") or ""),
        department=", ".join(c for c in (j.get("parentCategories") or []) if isinstance(c, str)),
        posted_at=_when(j.get("pubDate")),
        valid_through=_when(j.get("expiryDate")),
        company_name=re.sub(r"\s*-\s*Internal$", "", (j.get("companyName") or "").strip()),  # "Walmart - Internal"
    )
    low, high = _money(j.get("minSalary")), _money(j.get("maxSalary"))
    period = _PERIODS.get(str(j.get("salaryPeriod") or "").lower())
    if (low or high) and period:
        job.pay_min, job.pay_max, job.pay_period = low or high, high or low, period
        job.pay_currency = (j.get("currency") or "USD").upper()
    return job


class HimalayasAdapter(Adapter):
    ats = "himalayas"
    complete_feed = False
    aggregator = True
    min_interval_minutes = 60

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    first_scan: bool = False, **_) -> list[NormalizedJob]:
        jobs: list[NormalizedJob] = []
        seen: set[str] = set()
        for page in range(1, (FIRST_SCAN_PAGES if first_scan else PAGES_PER_POLL) + 1):
            if page > 1:
                await asyncio.sleep(PAGE_DELAY)
            resp = await http_util.get(client, API, params={"country": "US", "sort": "recent", "page": page},
                                       headers={"User-Agent": http_util.bot_user_agent()})
            resp.raise_for_status()
            batch = (resp.json() or {}).get("jobs") or []
            if not batch:
                break
            new = 0
            for j in batch:
                job = from_api(j)
                if not job or job.external_id in seen or classify(job.title) == "other":
                    continue
                seen.add(job.external_id)
                new += job.external_id not in known_ids
                jobs.append(job)
            if not new and page > 1 and not first_scan:
                break  # caught up with what we have
        return jobs
