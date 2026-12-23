"""Real employer names for boards that only had their code name ("Tjx", "Nghs", "Acadiahealthcare").

Boards added by harvesting or discovery are named from their slug (harvest.name_from_slug), so the Feed showed
the code instead of the employer: on 2026-11-15 over half of the newest 2,000 US jobs. Each such board is asked
once for the name it gives itself:
- Workday: the CXS job detail's hiringOrganization (several jobs; the name most of them give);
- Greenhouse: the board API's own name;
- any other board: a job page's JSON-LD hiringOrganization, else its <title> ("Rambus Careers",
  "Job Application for ... at Minitab", "... @ Horizon3").
A name is taken only if it plainly belongs to the slug (it contains the slug, or the slug is its initials), so a
subsidiary's legal name ("Marshalls of MA" on TJX's board) or a portal's name never replaces the employer. A
short code with no usable answer is shown in capitals ("TJX", "NGHS").

The board and its jobs are renamed together, with every name-derived field (company_key, fingerprint, H-1B
filings, E-Verify, employer kind). Runs with each discovery run (`name_some`, and `name_from_aggregators`, which
takes the name aggregator jobs give for a job on the board) and as a CLI:
    python -m app.pipeline.source_names [--limit N] [--dry-run] [--from-aggregators]
"""

from __future__ import annotations

import argparse
import asyncio
import html
import logging
import re
import time
from collections import Counter

import httpx
from sqlalchemy import select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models import Company, Job, JobText
from app.pipeline.harvest import legacy_name_from_slug, name_from_slug
from app.sources import ADAPTERS
from app.sources import http_util

log = logging.getLogger(__name__)

USER_AGENT = "job-portal-personal/0.1 (personal job search tool)"
_STOP = {"the", "of", "and", "&", "inc", "llc", "co", "corp", "corporation", "company", "group", "ltd", "lp", "llp"}
_GENERIC = {"confidential", "company", "hiring company", "careers", "jobs", "career site", "employer", "workday",
            "icims", "lever", "greenhouse", "ashby", "bamboohr", "smartrecruiters", "oracle", "successfactors"}
_TITLE_FORMS = [
    re.compile(r"job application for .+? at (.+)$", re.I),  # Greenhouse
    re.compile(r"^.+? @ (.+)$"),  # Ashby
    re.compile(r"^careers (?:at|\||-|–) (.+)$", re.I),
    re.compile(r"^(.+?) (?:careers|jobs|career site|job opportunities)(?: \| .*)?$", re.I),
    re.compile(r"^(.+?) - .+$"),  # Lever: "Employer - Title"
]


def needs_name(company: Company) -> bool:
    """A single employer's board still named after its slug."""
    if getattr(ADAPTERS.get(company.ats), "aggregator", False) or company.ats in ("yc", "website"):
        return False
    # Boards added before 2026-12-15 may still carry the portal's words ("External Careers Friedkin").
    if company.name in (name_from_slug(company.slug), name_from_slug(company.slug, keep_portal_words=True),
                        legacy_name_from_slug(company.slug)):
        return True
    # The raw lowercase slug as the name ("tanium", "maven agi", 2026-12-19 feed audit): lists gave it that way.
    name = company.name or ""
    return name.islower() and bool(_compact(name)) and _compact(name) in _compact(company.slug)


def _compact(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _slug_stem(company: Company) -> str:
    base = company.slug.split("|")[0]
    if "://" in base or "." in base:  # a host: careers-acme.icims.com, acme.avature.net/careers
        base = base.split("://", 1)[-1].split("/")[0]
        parts = [p for p in re.split(r"[.]", base) if p not in ("www", "com", "net", "io", "org", "icims", "avature",
                                                                   "careers", "jobs", "us", "en")]
        base = max(parts, key=len) if parts else base
        base = re.sub(r"^(careers|jobs|career)-|-(careers|jobs)$", "", base)
    stem = _compact(base)
    return stem.rstrip("0123456789") or stem  # "aecom2": a second board of AECOM


def belongs(name: str, company: Company) -> bool:
    """The name is this board's employer: it contains the slug, the slug contains it, or the slug is its initials."""
    stem = _slug_stem(company)
    # "&" spelled out too: "Levi Strauss & Co." for levistraussandco, while "AT&T" stays "att"
    return any(_belongs(name, stem, comp) for comp in {_compact(name), _compact(name.replace("&", " and "))})


def _belongs(name: str, stem: str, comp: str) -> bool:
    if not stem or not comp:
        return False
    if len(stem) >= 4 and (stem in comp or (len(comp) >= 4 and comp in stem)):
        return True
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _STOP]
    if stem in words:  # "The TJX Companies" for "tjx"
        return True
    initials = "".join(w[0] for w in words)
    if len(stem) >= 2 and stem in (initials, "".join(w[0] for w in re.findall(r"[a-z0-9]+", name.lower()))):
        return True
    return len(stem) >= 3 and (comp.startswith(stem) or stem.startswith(comp[: max(4, len(stem) - 2)]))


def tidy(name: str) -> str:
    """A display name: entities decoded, spaces collapsed, legal suffixes dropped, SHOUTING calmed."""
    from app.recruiters import short_company

    name = re.sub(r"\s+", " ", html.unescape(name or "")).strip(" -|,")
    short = short_company(name)
    # "Levi Strauss & Co." lost its "Co." to the suffix rule and read "Levi Strauss &" (2026-12-07)
    name = name if re.search(r"(&|(?<!\w)and)$", short.strip()) else short
    if name.isupper() and len(name) > 5:
        name = " ".join(w if len(w) <= 3 else "-".join(part.capitalize() for part in w.split("-"))
                        for w in name.split())
    return name


def fallback(company: Company) -> str | None:
    """No usable answer: a short code reads better in capitals ("Tjx" -> "TJX")."""
    if company.name.isalpha() and len(company.name) <= 4 and company.name != company.name.upper():
        return company.name.upper()
    return None


def _from_title(page: str) -> str | None:
    m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
    if not m:
        return None
    title = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
    for form in _TITLE_FORMS:
        if (hit := form.search(title)):
            return hit.group(1).strip()
    return None


def _from_page(page: str) -> str | None:
    org = http_util.json_ld_job(page).get("hiringOrganization")
    if isinstance(org, dict):
        org = org.get("name")
    if isinstance(org, str) and org.strip():
        return org.strip()
    return _from_title(page)


async def _workday_names(client: httpx.AsyncClient, slug: str) -> list[str]:
    from app.sources.workday import board_host

    tenant, wd, site = slug.split("|")
    base = f"{board_host(tenant, wd)}/wday/cxs/{tenant}/{site}"
    r = await http_util.post(client, base + "/jobs", json={"limit": 5, "offset": 0, "searchText": "", "appliedFacets": {}})
    names = []
    for posting in (r.json().get("jobPostings") or [])[:5]:
        if not posting.get("externalPath"):
            continue
        d = await http_util.get(client, base + posting["externalPath"])
        name = ((d.json().get("hiringOrganization") or {}).get("name") or "").strip()
        if name:
            names.append(name)
    return names


async def find_name(client: httpx.AsyncClient, company: Company, job_url: str | None) -> str | None:
    """The employer's own name for this board, or None."""
    candidates: list[str] = []
    try:
        if company.ats == "workday":
            candidates = await _workday_names(client, company.slug)
        elif company.ats == "greenhouse":
            r = await http_util.get(client, f"https://boards-api.greenhouse.io/v1/boards/{company.slug}")
            candidates = [r.json().get("name") or ""]
        if not any(candidates) and job_url:
            r = await http_util.get(client, job_url)
            candidates = [_from_page(r.text) or ""]
    except (httpx.HTTPError, ValueError, KeyError) as e:
        log.info("no name for %s (%s): %s", company.name, company.ats, e)
    return choose(company, candidates)


# Legal entities abroad and store or cost-centre codes: Workday's hiringOrganization is the legal entity of each job
# ("0704 Thermo Fisher Scientific Australia Pty", "12542 Citicorp Services India Private Limited", "Wal-Mart
# Canada", "Domino's Assistant Manager(03528)"), never a display name as it is.
_ABROAD = re.compile(r"\b(canada|brasil|brazil|australia|india|china|chn|uk|united kingdom|germany|deutschland|france|"
                     r"mexico|méxico|japan|singapore|ireland|netherlands|espa[nñ]a|spain|italia|italy|poland|polska|"
                     r"philippines|malaysia|korea|pty|ltda|gmbh|s\.?a\.?s?|s\.?r\.?l|b\.?v|private limited|pvt|"
                     r"limitada|kk|ag|ab|oy|as)\b", re.I)
_CODES = re.compile(r"^\d+\s+|\s*\(\w*\d\w*\)\s*$")
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’&.\-]*")


def _brand_span(name: str, stem: str) -> str | None:
    """The words of `name` that spell the board's slug: "Thermo Fisher" in "Thermo Fisher Scientific Australia Pty"
    for "thermofisher", "Wal-Mart" for "walmart", "Circle K" for "circlek"."""
    return _span(_WORD.findall(name), stem) or _span(_WORD.findall(name.replace("&", " and ")), stem, amp="&" in name)


def _span(words: list[str], stem: str, amp: bool = False) -> str | None:
    for i in range(len(words)):
        acc = ""
        for j in range(i, len(words)):
            acc += _compact(words[j])
            if acc == stem:
                span = " ".join(words[i:j + 1])
                return (span.replace(" and ", " & ") if amp else span).rstrip(".")
            if not stem.startswith(acc):
                break
    return None


def choose(company: Company, candidates: list[str]) -> str | None:
    """The display name from what the board says about itself, or None.

    1. The words that spell the slug, from the commonest answer ("Accenture" from "1500 Accenture do Brasil Ltda").
    2. Else a whole answer that belongs to the slug (initials: "Northeast Georgia Health System" for nghs), unless it
       names a legal entity abroad or carries codes.
    """
    found = _choose(company, candidates)
    old = company.name.split()
    if found and len(old) >= 2 and _compact(" ".join(old)).startswith(_compact(found)) \
            and _compact(found) != _compact(company.name):
        return None  # "Foundation" for foundation-robotics: the slug says more than the answer
    return found


def _choose(company: Company, candidates: list[str]) -> str | None:
    cleaned = [_CODES.sub("", tidy(c)).strip() for c in candidates if c and c.strip()]
    ranked = [n for n, _ in Counter(n for n in cleaned if n).most_common()]
    stem = _slug_stem(company)
    for name in ranked:
        if (span := _brand_span(name, stem)) and span.lower() not in _GENERIC:
            return span.upper() if len(span) <= 4 and span.isalpha() and span == span.capitalize() else span
    opaque = is_opaque_slug(company)
    for name in ranked:
        if (2 <= len(name) <= 60 and name.lower() not in _GENERIC and not _ABROAD.search(name)
                and not any(ch.isdigit() for ch in name) and (opaque or belongs(name, company))):
            return name
    return None


_GUID = re.compile(r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}", re.I)


def is_opaque_slug(company: Company) -> bool:
    """A board addressed by an id, not a name (an Ashby board at jobs.ashbyhq.com/deaa6ad2-d184-...: Spring
    Health, 2026-12-14). No name can "belong" to it, so the board's own answer is taken as it is; before, all 103
    Spring Health jobs showed "Deaa6Ad2 D184 436B B69E 17F761Da1D94"."""
    return bool(_GUID.search(company.slug.split("|")[0]))


def rename(session: Session, company: Company, new: str) -> int:
    """Rename a board and its jobs, with every field derived from the employer's name. Returns jobs changed."""
    from app.everify import status_for as everify_status
    from app.h1b import job_employer_kind, sponsor_index
    from app.pipeline.dedupe import fingerprint
    from app.pipeline.normalize import company_key

    old = company.name
    company.name = new
    key = company_key(new)
    index = sponsor_index(session)
    values = dict(company_name=new, company_key=key, everify=everify_status(session, new),
                  h1b_filings=index.filings(new), employer_kind=job_employer_kind(new, company.ats, index))
    rows = session.execute(select(Job.id, Job.title, Job.location).where(
        Job.company_id == company.id, Job.company_name == old)).all()
    for i in range(0, len(rows), 500):
        chunk = rows[i:i + 500]
        session.execute(update(Job).where(Job.id.in_([r.id for r in chunk])).values(**values)
                        .execution_options(synchronize_session=False))
        for r in chunk:
            session.execute(text("UPDATE jobs SET fingerprint = :f WHERE id = :i"),
                            {"f": fingerprint(key, r.title, r.location), "i": r.id})
    return len(rows)


async def _name_all(companies: list[tuple[Company, str | None]], concurrency: int) -> dict[int, str | None]:
    sem = asyncio.Semaphore(concurrency)
    out: dict[int, str | None] = {}
    async with http_util.client(timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT}) as client:
        async def one(c: Company, url: str | None):
            async with sem:
                out[c.id] = await find_name(client, c, url)
        await asyncio.gather(*(one(c, u) for c, u in companies))
    return out


def name_some(session: Session, limit: int = 300, dry_run: bool = False, concurrency: int = 8) -> dict:
    """Look up real names for up to `limit` code-named boards (busiest first) and rename them."""
    from app.models import ProbeCache

    asked = {k for (k,) in session.execute(select(ProbeCache.company_key).where(ProbeCache.company_key.like("name:%")))}
    todo = [c for c in session.scalars(select(Company).where(Company.enabled.is_(True)))
            if needs_name(c) and f"name:{c.id}" not in asked]
    if not todo:
        return {"asked": 0, "renamed": 0, "capitalised": 0, "jobs": 0, "examples": []}
    counts = dict(session.execute(text(
        f"SELECT company_id, count(*) FROM jobs INDEXED BY ix_jobs_company_described WHERE closed_at IS NULL "
        f"AND company_id IN ({','.join(str(c.id) for c in todo)}) GROUP BY company_id")).all())
    todo.sort(key=lambda c: -counts.get(c.id, 0))
    todo = todo[:limit]
    urls = {}
    for c in todo:
        urls[c.id] = session.scalar(select(Job.url).where(Job.company_id == c.id, Job.closed_at.is_(None)).limit(1))
    found = asyncio.run(_name_all([(c, urls[c.id]) for c in todo], concurrency))
    renamed = capitalised = jobs = 0
    examples = []
    for c in todo:
        new = found.get(c.id) or fallback(c)
        old = c.name
        if new and new != old:
            examples.append(f"{old} -> {new}")
            renamed += bool(found.get(c.id))
            capitalised += not found.get(c.id)
        if dry_run:
            continue
        # One board per transaction, retried while the pollers hold the write lock ("database is locked" ended
        # the first full run after 23 boards, 2026-11-15).
        for attempt in range(10):
            try:
                if new and new != old:
                    jobs += rename(session, c, new)
                session.merge(ProbeCache(company_key=f"name:{c.id}", found=(new or "")[:200]))
                session.commit()
                break
            except OperationalError as e:
                session.rollback()
                if "locked" not in str(e) or attempt == 9:
                    raise
                c = session.get(Company, c.id)  # reloaded as it was before the failed try
                time.sleep(3 * (attempt + 1))
    return {"asked": len(todo), "renamed": renamed, "capitalised": capitalised, "jobs": jobs, "examples": examples[:20]}


# A state code at the end of a slug ("baptisthealthal"). Not "co": "washingtonco" is Washington County, not Colorado.
_STATE_TAIL = re.compile(r"(al|ak|az|ar|ca|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|"
                         r"nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy|dc|us|usa)$")
_LEGAL_TAIL = re.compile(r"(llc|inc|corp|corporation|company|ltd|group)$")  # not "co": "washingtonco" is a county
_LINK_WORDS = {"&", "and", "of", "the", "for", "de", "la"}


def camel_name(company: Company) -> str | None:
    """A slug written in CamelCase spells its own words: SmartRecruiters' "NorthwesternMedicine" ->
    "Northwestern Medicine", "AIRCommunities" -> "AIR Communities"."""
    base = company.slug.split("|")[0].rstrip("0123456789")  # "Avaloq1": a second board, not part of the name
    # Only plain Capitalised words: a capital run is ambiguous ("OUTsurance" is not "OU Tsurance", "GPTZero").
    if not re.fullmatch(r"(?:[A-Z][a-z]+)+", base):
        return None
    words = re.findall(r"[A-Z][a-z]+", base)
    return " ".join(w.lower() if i and w.lower() in _LINK_WORDS else w for i, w in enumerate(words)) \
        if len(words) >= 2 else None


def _stems(company: Company) -> list[str]:
    """The slug's letters, and the same without a trailing legal word or state code ("baptisthealthal" is Baptist
    Health in Alabama, "endeavorschoolsllc" Endeavor Schools)."""
    stem = _slug_stem(company)
    out = [stem]
    for tail in (_LEGAL_TAIL, _STATE_TAIL):
        shorter = tail.sub("", out[-1])
        if shorter != out[-1] and len(shorter) >= 6:
            out.append(shorter)
    return out


def name_in_text(company: Company, texts: list[str]) -> str | None:
    """The employer's name as its own job postings write it: a run of capitalised words whose letters spell the slug
    ("Armstrong Fluid Technology" for armstrongfluidtechnology, "St. Louis County" for stlouiscountymo). Splitting the
    slug by a word list gave "Arm Strong" and "To M Tailor"; the postings have the real spelling."""
    found: Counter = Counter()
    for stem in _stems(company):
        for t in texts:
            words = _WORD.findall(t or "")
            for i, w in enumerate(words):
                if not w[:1].isupper() or not stem.startswith(_compact(w)[:1] or "#"):
                    continue
                acc = ""
                for j in range(i, min(i + 8, len(words))):
                    acc += _compact(words[j])
                    if not (words[j][:1].isupper() or words[j].lower() in _LINK_WORDS):
                        break
                    if acc == stem:
                        found[" ".join(words[i:j + 1]).rstrip(".,")] += 1
                        break
                    if not stem.startswith(acc):
                        break
        if found:
            break
    if not found:
        return None
    name = found.most_common(1)[0][0]
    bare = re.sub(r"(?:'s|’s|'|’)$", "", name)  # "Nooks'" (a possessive), but "Pilgrim's" for pilgrims
    if _compact(bare) in _stems(company):
        name = bare
    return None if name.lower() in _GENERIC else tidy(name)


def name_from_own_jobs(session: Session, limit: int = 300, dry_run: bool = False) -> dict:
    """Boards still named after their slug after their own page gave no name (`name_some` asked once): read the
    board's own postings (titles and up to 8 descriptions) and its CamelCase slug for the spelling. No requests.
    Each board is tried once (probe_cache `name2:<id>`). 37 of the newest 4,000 feed jobs' boards were such
    (2026-12-16: "Morristechnology", "Stlouiscountymo", "Northwesternmedicine")."""
    from app.models import ProbeCache

    tried = {k for (k,) in session.execute(select(ProbeCache.company_key).where(ProbeCache.company_key.like("name2:%")))}
    todo = [c for c in session.scalars(select(Company).where(Company.enabled.is_(True)))
            if f"name2:{c.id}" not in tried and needs_name(c)][:limit]
    renamed, jobs, examples = 0, 0, []
    for c in todo:
        texts = [d for (d,) in session.execute(
            select(JobText.description).select_from(Job).join(JobText, JobText.job_id == Job.id).where(Job.company_id == c.id, Job.closed_at.is_(None),
                                          Job.described.is_(True)).limit(8))]
        new = name_in_text(c, texts) or camel_name(c)  # the postings' own spelling first
        if new and _compact(new) != _compact(c.name) and not belongs(new, c):
            new = None
        if new and new != c.name:
            examples.append(f"{c.name} -> {new}")
            renamed += 1
            if not dry_run:
                jobs += rename(session, c, new)
        if not dry_run:
            session.merge(ProbeCache(company_key=f"name2:{c.id}", found=(new or "")[:200]))
            session.commit()
    return {"tried": len(todo), "renamed": renamed, "jobs": jobs, "examples": examples[:20]}


_STARTUP_ATS = {"ashby", "gem", "greenhouse", "lever", "rippling", "workable", "breezy", "recruitee", "pinpoint",
                "teamtailor"}


def _glued(name: str) -> bool:
    """One lowercase word of 8+ letters after a capital ("Redlobster"): a slug name the words were never put back in."""
    n = (name or "").strip()
    return len(n) >= 8 and " " not in n and n[1:].islower()


def registry_names(session: Session, wanted: set[str]) -> dict[str, set[str]]:
    """For each glued name in `wanted`, the DOL H-1B and E-Verify employer names whose first words glue to it."""
    found: dict[str, set[str]] = {}

    def add(name: str) -> None:
        words = re.findall(r"[A-Za-z0-9&']+", name or "")
        glue = ""
        for k, w in enumerate(words):
            glue += re.sub(r"[^a-z0-9]", "", w.lower())
            if len(glue) > 40:
                break
            if glue in wanted:
                found.setdefault(glue, set()).add(" ".join(words[: k + 1]))

    for (n,) in session.execute(text("SELECT name FROM h1b_sponsors")):
        add(n)
    for (n,) in session.execute(text("SELECT DISTINCT name FROM everify_accounts")):
        add(n)
    return found


def split_glued(old: str, forms: set[str], texts: list[str]) -> str | None:
    """The spaced spelling of a glued name, from the government lists' forms, or None. Every form must have words
    (a list also writing it as one word: "Salesforce", none); the board's own postings must not write it glued more
    often than spaced ("Rockwool", "Pennylane", "Everlywell" are brands)."""
    forms = {f for f in forms if not f.endswith("&")}
    plain = {re.sub(r"[^a-z0-9 ]", "", f.lower()) for f in forms}
    if not forms or len(plain) != 1 or any(" " not in f for f in plain):
        return None
    mixed = sorted(f for f in forms if not f.isupper() and not f.islower())
    pick = mixed[0] if mixed else " ".join(
        w if w.upper() in ("LLC", "INC", "USA", "IT", "AI") else w.capitalize() for w in sorted(forms)[0].split())
    words = re.findall(r"[A-Za-z0-9]+", pick)
    body = " ".join(texts)
    glued = len(re.findall(r"(?<![a-z0-9])" + re.escape("".join(words)) + r"(?![a-z0-9])", body, re.I))
    spaced = len(re.findall(r"(?<![a-z0-9])" + r"[\s\-&']*".join(map(re.escape, words)) + r"(?![a-z0-9])", body, re.I))
    return None if glued > spaced - glued else pick


def name_from_registries(session: Session, limit: int = 2000, dry_run: bool = False) -> dict:
    """Glued slug names ("Redlobster", "Tranetechnologies") get their words back from the DOL H-1B and E-Verify
    employer lists when exactly one spelling there glues to the name (2026-12-23: 957 boards, 29,000 jobs).
    A board on a startup ATS whose postings give no evidence is left alone (brands are often one word there).
    Each board is tried once (probe_cache `name3:<id>`). No requests."""
    from app.models import ProbeCache
    from app.sources import ADAPTERS

    tried = {k for (k,) in session.execute(select(ProbeCache.company_key).where(ProbeCache.company_key.like("name3:%")))}
    todo = [c for c in session.scalars(select(Company).where(Company.enabled.is_(True)))
            if f"name3:{c.id}" not in tried and _glued(c.name)
            and not getattr(ADAPTERS.get(c.ats), "aggregator", False)][:limit]
    if not todo:
        return {"tried": 0, "renamed": 0}
    found = registry_names(session, {_compact(c.name) for c in todo})
    renamed, jobs, examples = 0, 0, []
    for c in todo:
        new = None
        forms = found.get(_compact(c.name))
        if forms:
            ids = [i for (i,) in session.execute(text(
                "SELECT id FROM jobs INDEXED BY ix_jobs_company_sync WHERE company_id = :c LIMIT 15"), {"c": c.id})]
            texts = [d for (d,) in session.execute(select(JobText.description).where(JobText.job_id.in_(ids)))] if ids else []
            new = split_glued(c.name, forms, texts)
            if new and not texts and c.ats in _STARTUP_ATS:
                new = None
        if new and new != c.name:
            examples.append(f"{c.name} -> {new}")
            renamed += 1
            if not dry_run:
                jobs += rename(session, c, new)
        if not dry_run:
            session.merge(ProbeCache(company_key=f"name3:{c.id}", found=(new or "")[:200]))
            session.commit()
    return {"tried": len(todo), "renamed": renamed, "jobs": jobs, "examples": examples[:20]}


AGGREGATOR_NAME_DAYS = 120
_AGG_MARK = "aggnames:last_job_id"


def name_from_aggregators(session: Session, dry_run: bool = False, days: int = AGGREGATOR_NAME_DAYS) -> dict:
    """Real names for code-named boards from the employer names aggregators give for jobs that link to them.

    SimplifyJobs, Google Jobs, HN and the remote boards name the employer of each job, and their apply links often
    lead to a board of ours that is still named after its slug ("Troweprice", "Freddiemac"). On 2026-12-07 a
    one-off pass renamed 134 boards that way (815 code-named boards appear in aggregator links). Hourly in upkeep:
    only aggregator jobs found since the last run are read (probe_cache `aggnames:last_job_id`); the first run reads
    the last `days`. The same rules as `name_some` decide (`belongs`, `choose`), so a subsidiary or portal name
    never replaces the employer. JazzHR is left out: its names come from its own URLs, not another site's.
    """
    from datetime import datetime, timedelta, timezone

    from app.models import ProbeCache
    from app.pipeline.detect import detect_board
    from app.pipeline.harvest import board_key

    agg = [a for a, ad in ADAPTERS.items() if getattr(ad, "aggregator", False) and a != "jazzhr"]
    companies = list(session.scalars(select(Company)))
    agg_ids = [c.id for c in companies if c.ats in agg]
    mark = session.get(ProbeCache, _AGG_MARK)
    after = int(mark.found) if mark and (mark.found or "").isdigit() else 0
    out = {"jobs_read": 0, "boards_seen": 0, "renamed": 0, "jobs": 0, "examples": []}
    if not agg_ids:
        return out
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = session.execute(text(
        f"SELECT id, company_name, url FROM jobs WHERE id > :after AND company_id IN ({','.join(map(str, agg_ids))}) "
        "AND first_seen_at > :since AND url IS NOT NULL"), {"after": after, "since": since.strftime("%Y-%m-%d %H:%M:%S")}).all()
    out["jobs_read"] = len(rows)
    if not rows:
        return out
    by_key = {board_key(c.ats, c.slug): c for c in companies if needs_name(c)}
    names: dict[int, Counter] = {}
    for _id, name, url in rows:
        hit = detect_board(url)
        c = by_key.get(board_key(*hit)) if hit else None
        if c is not None and name and name.strip():
            names.setdefault(c.id, Counter())[tidy(name)] += 1
    out["boards_seen"] = len(names)
    for cid, counts in names.items():
        c = session.get(Company, cid)
        cands = [n for n, _ in counts.most_common() if belongs(n, c)]
        new = choose(c, cands) if cands else None
        if not new or new == c.name:
            continue
        out["examples"].append(f"{c.name} -> {new}")
        out["renamed"] += 1
        if dry_run:
            continue
        for attempt in range(10):
            try:
                out["jobs"] += rename(session, c, new)
                session.commit()
                break
            except OperationalError as e:
                session.rollback()
                if "locked" not in str(e) or attempt == 9:
                    raise
                c = session.get(Company, cid)
                time.sleep(3 * (attempt + 1))
    if not dry_run:
        session.merge(ProbeCache(company_key=_AGG_MARK, found=str(max(r[0] for r in rows))))
        session.commit()
    out["examples"] = out["examples"][:20]
    return out


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    ap = argparse.ArgumentParser(description="Real employer names for boards named after their slug.")
    ap.add_argument("--limit", type=int, default=300)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--from-aggregators", action="store_true",
                    help="name boards from the employer names aggregator jobs give (no requests)")
    args = ap.parse_args()
    from app.db import SessionLocal

    with SessionLocal() as session:
        result = (name_from_aggregators(session, args.dry_run) if args.from_aggregators
                  else name_some(session, args.limit, args.dry_run, args.concurrency))
    for e in result.pop("examples"):
        print(" ", e)
    print(result)


if __name__ == "__main__":
    main()
