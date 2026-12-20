"""Google for Jobs, via the JSearch API on RapidAPI.

Google indexes postings from LinkedIn, Indeed, Glassdoor, ZipRecruiter and company career sites, so this is
how LinkedIn-only jobs get into the feed without scraping LinkedIn. Each source row is one saved search:

    - name: "Google Jobs: data analyst"
      ats: jsearch
      slug: "query=data analyst jobs in USA&date_posted=today"

Any JSearch /search parameter can go in the slug (query, date_posted, employment_types, job_requirements,
remote_jobs_only, country, num_pages...), plus our own `every=MINUTES` (that search's own interval) and
`employer=NAME` (keep only jobs whose employer name starts with it), neither sent to the API: a daily search for one
employer whose site refuses readers (Tesla, 2026-12-11; "Tesla data OR software jobs" found only jobs mentioning
Tesla, "Tesla jobs in USA" found Tesla's own). Needs JSEARCH_API_KEY (free tier: 200 requests/month).
"""

import re
from urllib.parse import parse_qsl, urlsplit

import httpx

from app.config import settings
from app.sources.base import Adapter, NormalizedJob, from_epoch_ms, parse_deadline, parse_iso

API = "https://jsearch.p.rapidapi.com/search-v2"  # the old "/search" endpoint was retired


def _apply_url(j: dict) -> str:
    # Prefer applying on the employer's own site over LinkedIn/Indeed when Google knows it.
    for option in j.get("apply_options") or []:
        if option.get("is_direct") and option.get("apply_link"):
            return option["apply_link"]
    return j.get("job_apply_link") or j.get("job_google_link") or ""


# Hosts that only repost other sites' jobs (often stale, behind sign-ups), free web hosts a spam post sits on, and
# "employers" that are no employer (2026-12-19 feed audit: "Southwest Airlines Data Entry Jobs" on infinityfreeapp.com,
# "Remote Freelance", jooble/recruit.net/whatjobs copies). LinkedIn, Indeed and ZipRecruiter links stay: they are how
# jobs found only there reach the feed.
_REPOST_HOSTS = re.compile(r"(?:^|\.)(?:jooble\.org|recruit\.net|jobright\.ai|learn4good\.com|talents\.vaia\.com|"
                           r"whatjobs\.com|jobsora\.com|jobilize\.com|talent\.com|careerjet\.com|adzuna\.com|jobs2careers\.com|jobrapido\.com|lensa\.com|"
                           r"infinityfreeapp\.com|000webhostapp\.com|wixsite\.com|blogspot\.com|weebly\.com|"
                           r"sites\.google\.com|carrd\.co)$", re.I)
_NO_EMPLOYER = re.compile(r"^(?:remote freelance|freelance|tech consulting|placements?\s*\d*|confidential|"
                          r"hiring now|work from home|data entry)\b", re.I)


def junk(j: dict, url: str) -> bool:
    """A Google for Jobs result that is a repost or spam, not an employer's posting."""
    host = (urlsplit(url).hostname or "").lower()
    return bool(_REPOST_HOSTS.search(host)) or bool(_NO_EMPLOYER.match((j.get("employer_name") or "").strip()))


def _description(j: dict) -> str:
    text = j.get("job_description") or ""
    highlights = j.get("job_highlights") or {}
    for section in ("Qualifications", "Responsibilities"):
        items = highlights.get(section) or []
        if items and not all(item in text for item in items):
            text += f"\n\n{section}:\n" + "\n".join(f"- {item}" for item in items)
    return text.strip()


class JSearchAdapter(Adapter):
    ats = "jsearch"
    complete_feed = False  # a search, not a full listing
    aggregator = True

    @property
    def min_interval_minutes(self) -> int:  # type: ignore[override]
        return settings.jsearch_min_interval_minutes

    def interval_for(self, slug: str) -> int:
        every = dict(parse_qsl(slug)).get("every", "")
        return int(every) if every.isdigit() else self.min_interval_minutes

    def is_configured(self) -> bool:
        return bool(settings.jsearch_api_key)

    async def fetch(self, client: httpx.AsyncClient, slug: str, **_) -> list[NormalizedJob]:
        ours = ("every", "employer")  # our own settings, never sent to the API
        params = {"date_posted": "today", "num_pages": "1", "country": "us",
                  **{k: v for k, v in parse_qsl(slug) if k not in ours}}
        employer = dict(parse_qsl(slug)).get("employer", "").lower()
        resp = await client.get(
            API,
            params=params,
            headers={"X-RapidAPI-Key": settings.jsearch_api_key, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"},
        )
        resp.raise_for_status()
        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict):  # some responses nest the list
            data = data.get("jobs") or data.get("data")
        if data is None and isinstance(body, dict) and body.get("status") == "OK":
            data = []  # no results: the answer carries no "data" at all
        if not isinstance(data, list):
            raise ValueError(f"unexpected JSearch response: {str(body)[:200]}")
        jobs = []
        for j in data:
            if not isinstance(j, dict) or not j.get("job_id"):
                continue
            if employer and not (j.get("employer_name") or "").lower().startswith(employer):
                continue  # "Tesla jobs" also finds jobs that only mention Tesla
            url = _apply_url(j)
            if junk(j, url):
                continue
            place = ", ".join(x for x in (j.get("job_city"), j.get("job_state"), j.get("job_country")) if x)
            publisher = j.get("job_publisher") or ""
            jobs.append(
                NormalizedJob(
                    external_id=j["job_id"],
                    title=(j.get("job_title") or "").strip(),
                    url=url,
                    locations=[place or j.get("job_location") or ""],
                    remote=bool(j.get("job_is_remote")),
                    description=_description(j),
                    department=f"via {publisher}" if publisher else "",
                    posted_at=parse_iso(j.get("job_posted_at_datetime_utc")) or from_epoch_ms(
                        j["job_posted_at_timestamp"] * 1000 if j.get("job_posted_at_timestamp") else None
                    ),
                    company_name=(j.get("employer_name") or "").strip(),
                    # Google for Jobs' expiry (the posting's validThrough); a search isn't a complete feed, so these
                    # jobs close on it (poller.close_past_deadline). Not measured: the free plan is 200 calls a month.
                    valid_through=parse_deadline(j.get("job_offer_expiration_datetime_utc") or (
                        j["job_offer_expiration_timestamp"] * 1000 if j.get("job_offer_expiration_timestamp") else None)),
                )
            )
        return jobs
