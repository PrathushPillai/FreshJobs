"""Fetch a job's description on demand, when someone opens a job that was saved without one.

Background enrichment (poller, `enrich_per_poll`) fills in descriptions slowly: about 340k older Workday jobs
were listed without one on purpose (`BASELINE_DETAIL_DAYS`), and lists like SimplifyJobs carry only a stub.
Opening such a job asks its source directly:
- Workday: the CXS job API (`liveness._workday_api`), field jobPostingInfo.jobDescription
- Lever: api.lever.co/v0/postings/{company}/{id}, built with every section (`lever_description`)
- Greenhouse: boards-api.greenhouse.io/v1/boards/{board}/jobs/{id}
- anything else: the page's schema.org JobPosting (JSON-LD), which most career sites and ATSs embed, else a
  Phenom page's embedded `phApp.ddo` job (Phenom pages carry no JSON-LD; TJX, CVS, O'Reilly... since 2026-11-17)
"""

import html
import re
from urllib.parse import urlparse

import httpx

from app.pipeline.liveness import _workday_api
from app.pipeline.normalize import html_to_text
from app.sources.greenhouse import greenhouse_pay
from app.sources.http_util import json_ld_jobs, ld_pay
from app.sources.lever import lever_description, lever_get, lever_pay
from app.sources import phenom

_LEVER = re.compile(r"^/([^/]+)/([0-9a-f-]{36})")
_GREENHOUSE = re.compile(r"^/([^/]+)/jobs/(\d+)")
# LinkedIn, Indeed and Glassdoor are never fetched (their terms).
_TAG = re.compile(r"</?(?:p|div|br|li|ul|span|strong|b)(?:\s[^>]*)?/?>", re.I)
_SKIP = ("linkedin.com", "indeed.com", "glassdoor.com")


async def fetch_description(client: httpx.AsyncClient, url: str, pay: dict | None = None) -> str | None:
    """The job's description as plain text, or None if the source gave none. `pay`, if given, receives the
    posting's own pay fields where the source has them (Greenhouse pay ranges, Lever salaryRange, JSON-LD
    baseSalary): the job panel's on-demand description fills pay too."""
    pay = pay if pay is not None else {}
    p = urlparse(url or "")
    host = (p.hostname or "").lower()
    if not host or any(host == h or host.endswith("." + h) for h in _SKIP):
        return None
    try:
        api = _workday_api(url)
        if api:
            r = await client.get(api, headers={"Accept": "application/json"})
            if r.status_code == 200:
                return html_to_text((r.json().get("jobPostingInfo") or {}).get("jobDescription") or "") or None
            return None
        if host in ("jobs.lever.co", "jobs.eu.lever.co") and (m := _LEVER.match(p.path)):
            r = await lever_get(client, m.group(1), path=f"/{m.group(2)}")
            if r.status_code != 200:
                return None
            pay.update(lever_pay(r.json().get("salaryRange")))
            return lever_description(r.json()) or None
        if host.endswith("greenhouse.io") and (m := _GREENHOUSE.match(p.path)):
            r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}",
                                 params={"pay_transparency": "true"})
            if r.status_code == 200:
                pay.update(greenhouse_pay(r.json().get("pay_input_ranges")))
                return html_to_text(html.unescape(r.json().get("content") or "")) or None  # it's HTML-escaped
        r = await client.get(url)
        if r.status_code != 200:
            return None
        for posting in json_ld_jobs(r.text):
            text = html_to_text(str(posting.get("description") or ""))
            if _TAG.search(text):  # HTML escaped twice (TJX's Phenom pages): one pass leaves the tags as text
                text = html_to_text(text)
            if text.strip():
                pay.update(ld_pay(posting))
                return text
        if ".applytojob.com/" in url:  # JazzHR pages without JSON-LD (2026-12-15)
            from app.sources.base import NormalizedJob
            from app.sources.jazzhr import page_details
            return page_details(NormalizedJob(external_id="", title="", url=url), r.text).description or None
        if "OpportunityDetail" in url:  # UKG Pro Recruiting job pages (2026-12-21)
            from app.sources.ukg import detail_data
            if data := detail_data(r.text):
                return html_to_text(data.get("Description") or "") or None
        if phenom.PAGE_MARKER.search(r.text):
            job = ((phenom.ddo(r.text).get("jobDetail") or {}).get("data") or {}).get("job") or {}
            return html_to_text(job.get("description") or "") or None
    except (httpx.HTTPError, ValueError):
        return None
    return None
