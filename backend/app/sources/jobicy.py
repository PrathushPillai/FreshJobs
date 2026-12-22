"""Jobicy remote-job board (aggregator, no key), 2026-12-21.

`GET https://jobicy.com/api/v2/remote-jobs?count=50&geo=usa[&cursor=...]`: the last week's remote jobs open to the
US, 50 a page with `nextCursor`, each with its full description (HTML), company, level, pay, published and expiry
dates and its Jobicy page URL. Published with a 3-hour delay.

Terms: data may be stored, cached and shown with Jobicy credited by a direct link (the job panel's source links
to it); application buttons go to the job's URL from the feed (its Jobicy page); sync at most hourly. robots.txt
allows /api (the RSS feed at /feed is disallowed, so it isn't used). IT only: "other" titles are left out.
"""
from __future__ import annotations

import asyncio
from typing import Set

import httpx

from app.pipeline.normalize import html_to_text
from app.pipeline.tech_roles import classify
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_deadline, parse_iso

API = "https://jobicy.com/api/v2/remote-jobs"
MAX_PAGES = 6
PAGE_DELAY = 2.0
_PERIODS = {"yearly": "year", "annual": "year", "monthly": "month", "weekly": "week", "daily": "day",
            "hourly": "hour"}


def _money(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def from_api(j: dict) -> NormalizedJob | None:
    if not isinstance(j, dict) or not j.get("id") or not (j.get("jobTitle") or "").strip() or not j.get("url"):
        return None
    geo = (j.get("jobGeo") or "").strip()
    job = NormalizedJob(
        external_id=str(j["id"]),
        title=html_to_text(j["jobTitle"]).strip(),
        url=j["url"],
        locations=["United States"] if geo.lower() in ("usa", "us", "united states", "") else [geo],
        remote=True,
        description=html_to_text(j.get("jobDescription") or ""),
        department=", ".join(x for x in (j.get("jobIndustry") or []) if isinstance(x, str)),
        posted_at=parse_iso(j.get("pubDate")),
        valid_through=parse_deadline(parse_iso(j.get("expiryDate"))),
        company_name=html_to_text(j.get("companyName") or "").strip(),
    )
    low, high = _money(j.get("salaryMin")), _money(j.get("salaryMax"))
    period = _PERIODS.get(str(j.get("salaryPeriod") or "").lower())
    if (low or high) and period:
        job.pay_min, job.pay_max, job.pay_period = low or high, high or low, period
        job.pay_currency = (j.get("salaryCurrency") or "USD").upper()
    return job


class JobicyAdapter(Adapter):
    ats = "jobicy"
    complete_feed = False
    aggregator = True
    min_interval_minutes = 60  # "no more than once per hour"

    async def fetch(self, client: httpx.AsyncClient, slug: str, *, known_ids: Set[str] = frozenset(),
                    **_) -> list[NormalizedJob]:
        jobs: list[NormalizedJob] = []
        cursor = None
        for page in range(MAX_PAGES):
            if page:
                await asyncio.sleep(PAGE_DELAY)
            params = {"count": 50, "geo": "usa"}
            if cursor:
                params["cursor"] = cursor
            resp = await http_util.get(client, API, params=params, headers={"User-Agent": http_util.bot_user_agent()})
            resp.raise_for_status()
            body = resp.json() or {}
            new = 0
            for j in body.get("jobs") or []:
                job = from_api(j)
                if job and classify(job.title) != "other":
                    new += job.external_id not in known_ids
                    jobs.append(job)
            cursor = body.get("nextCursor")
            if not body.get("hasMore") or not cursor or (page and not new):
                break
        return jobs
