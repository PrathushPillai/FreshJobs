"""JobScore career sites (careers.jobscore.com/careers/{slug}), 2026-12-19.

One public JSON feed per board, every open job with its description, city, state, remote flag and opened date:
https://careers.jobscore.com/jobs/{slug}/feed.json. robots.txt disallows only /apply_flow/ and lists a sitemap of
every board (`sitemaps/careers.xml.gz`, 245 boards and ~1,800 jobs that day); the terms have no robot clause.
Small US employers and staffing firms (PTP, Ierus...): about 180 IT-looking titles.

slug: the board's company code, e.g. "ptp".
"""
from __future__ import annotations

import re

import httpx

from app.pipeline.normalize import html_to_text
from app.sources import http_util
from app.sources.base import Adapter, NormalizedJob, parse_iso

HOST = "https://careers.jobscore.com"
SITEMAP = "https://assets.jobscore.com/sitemaps/careers/sitemap.xml.gz"  # where /sitemaps/careers.xml.gz redirects
_DETECT = re.compile(r"careers\.jobscore\.com/(?:careers|jobs)/([A-Za-z0-9_-]+)", re.I)
PAGE_MARKER = re.compile(r"careers\.jobscore\.com/(?:careers|jobs)/[A-Za-z0-9_-]{1,80}", re.I)


def detect(url: str) -> str | None:
    m = _DETECT.search(url or "")
    return m.group(1).lower() if m else None


def slug_from_page(url: str, html: str) -> str | None:
    return detect(url) or detect(html or "")


def _place(j: dict) -> str:
    country = j.get("country") or ""
    country = "United States" if country.upper() in ("US", "USA") else country
    return ", ".join(p for p in (j.get("city"), j.get("state"), country) if p) or (j.get("location") or "")


class JobScoreAdapter(Adapter):
    ats = "jobscore"
    lane = "hr"  # one shared host, polite: a handful at a time
    max_concurrency = 3
    min_interval_minutes = 30

    async def fetch(self, client: httpx.AsyncClient, slug: str, **_) -> list[NormalizedJob]:
        resp = await http_util.get(client, f"{HOST}/jobs/{slug}/feed.json",
                                   headers={"User-Agent": http_util.bot_user_agent()})
        if resp.status_code == 404:
            raise ValueError(f"no JobScore board {slug!r}")
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError("unexpected JobScore feed")
        jobs = []
        for j in body.get("jobs") or []:
            if not isinstance(j, dict) or not j.get("id") or not j.get("title"):
                continue
            remote = str(j.get("remote") or "").lower().startswith("yes") or (j.get("location") or "").lower() == "remote"
            place = _place(j)
            jobs.append(NormalizedJob(
                external_id=str(j["id"]),
                title=j["title"].strip(),
                url=j.get("detail_url") or f"{HOST}/careers/{slug}/jobs/{j.get('url_slug') or j['id']}",
                locations=[place] if place else [],
                remote=remote,
                description=html_to_text(j.get("description") or ""),
                department=j.get("department") or "",
                posted_at=parse_iso(j.get("opened_date") or j.get("created_on")),
            ))
        return jobs
