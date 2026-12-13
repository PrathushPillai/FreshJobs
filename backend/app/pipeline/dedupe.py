import hashlib
import re
from datetime import datetime, timedelta
from functools import lru_cache

from sqlalchemy import inspect, or_, select
from sqlalchemy.orm import Session

from app.models import Company, Job
from app.pipeline.normalize import normalize_location, normalize_title

SIMILARITY_THRESHOLD = 0.85
# A copy on another of the employer's sources in the same city (or behind the same link) needs less: each platform
# wraps the text in its own header and footer (Boeing's Radancy pages open with "Job Description / At Boeing, we
# innovate..."; Workday's don't), so one posting's two copies measured 0.70-0.85 (2026-12-12 sample: 15 of 16 at 0.7+
# were the same job). Not for the same board, nor another city: there 0.6-0.85 was mostly another team's opening
# under a generic title (Oracle "Principal Program Manager", Google "Field Sales Representative III").
CROSS_SOURCE_SIMILARITY = 0.7
SHORT_DESCRIPTION = 400  # an aggregator's stub ("Category: ... Terms: ...") or a snippet: too short to compare


_LOCALE = re.compile(r"/[a-z]{2}(-[a-z]{2})?(?=/)")
_APPLY_TAIL = re.compile(r"/(apply|application|applynow|job)/?$")


# Query parameters that name the job itself: "carvana.com/careers/apply?gh_jid=8476545" (a Greenhouse board on the
# employer's own site). Dropping them made every such link one key, so two jobs there were "the same posting".
_JOB_ID_PARAMS = {"gh_jid", "jid", "jobid", "job_id", "jobreqid", "reqid", "req_id", "requisitionid", "postingid",
                  "id", "job", "pid"}


def url_key(url: str) -> str:
    """An apply link reduced to host and path, so one posting reached two ways compares equal:
    "https://jobs.ashbyhq.com/x/123/application" and "https://jobs.ashbyhq.com/x/123", or a Workday link with
    and without its "/en-US" locale. Case and the query string (tracking, ?mobile=true) are dropped, except a
    parameter that is the job's id (`_JOB_ID_PARAMS`)."""
    u, _, query = (url or "").strip().lower().split("#", 1)[0].partition("?")
    u = u.split("://", 1)[-1].removeprefix("www.")
    u = _LOCALE.sub("", u, count=1)
    u = _APPLY_TAIL.sub("", u.rstrip("/")).rstrip("/")
    ids = sorted(p for p in query.split("&") if p.partition("=")[0] in _JOB_ID_PARAMS and p.partition("=")[2])
    return f"{u}?{'&'.join(ids)}" if u and ids else u


def _places(location: str) -> set[tuple[str, str]]:
    from app.pipeline.locations import parse_locations

    return {(p.city.lower(), p.state) for p in parse_locations(location or "") if p.city and p.state}


def same_posting(a_url: str, a_location: str, b_url: str, b_location: str) -> bool:
    """Two listings of one role at one employer (already the same title) are the same posting: the same apply
    link, or the same city."""
    if url_key(a_url) and url_key(a_url) == url_key(b_url):
        return True
    return bool(_places(a_location) & _places(b_location))


def fingerprint(company_key: str, title: str, location: str) -> str:
    key = f"{company_key}|{normalize_title(title)}|{normalize_location(location)}"
    return hashlib.sha1(key.encode()).hexdigest()


# Title key (2026-12-12): one role written two ways at one employer. Measured on the server's open IT jobs first seen
# in two weeks: "Sr. Data Scientist" / "Senior Data Scientist", "Software Engineer II" / "Software Engineer 2",
# "Cash & Collateral Analyst" / "Cash and Collateral Analyst", a requisition number ("Computer Systems
# Analyst-14376", "1189764: Credit Support Analyst", "#50405 Data Annotator"),
# or a work mode tacked on ("Principal Data Engineer-Remote", "Hardware Engineer Hybrid").
# Kept apart on purpose: levels ("Engineer 2" vs "Engineer 3"), years ("2026" vs "2027 Intern": another cohort), and
# any other suffix ("Software Engineer - Data Platform", "Senior Manager, CRM": another team). The key only picks
# candidates: a repost still needs a near-identical description (or, for a copy on another source, the same link
# or city), and `fingerprint` keeps `normalize_title`, so stored fingerprints stay comparable.
_TITLE_WORDS = {"sr": "senior", "snr": "senior", "jr": "junior", "mgr": "manager", "engr": "engineer",
                "assoc": "associate", "admin": "administrator", "dir": "director", "mgmt": "management",
                "vp": "vice president", "svp": "senior vice president", "avp": "assistant vice president",
                "i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5"}
_WORK_MODE = (r"(?:100%\s*)?(?:fully\s+)?(?:remote|hybrid|on-?site|in[- ]office|telecommute|work from home|wfh|usa?|"
              r"united states|nationwide|multiple locations|various locations)")
# ", Remote", " - Hybrid / Onsite", " - Remote, US" at the end of a title. A city stays: "Team Lead - Omaha, NE" and
# "Team Lead - Greensboro, NC" are two openings (Carvana's markets, Barbaricum's sites: 8 of 20 sampled matches when
# places were dropped too).
_MODE_SUFFIX = re.compile(
    r"\s*(?:\s[-–—|]\s?|[-–—|:,]\s*)"
    rf"{_WORK_MODE}(?:\s*(?:/|or|-)\s*{_WORK_MODE})*(?:\s*(?:,|-)?\s*(?:us|usa|united states))?\s*$")
_TAIL_MODE = re.compile(r"\s+(?:remote|hybrid|on-?site)$")
_LEAD_MODE = re.compile(rf"^(?:{_WORK_MODE})\s*[-–:,|]?\s+")
_COPY_OF = re.compile(r"^(?:copy of\s+)+")  # an ATS's duplicated draft ("Copy of Copy of Data Analyst")
# A requisition number of 4+ digits (never a year: "2027 Software Engineer Intern" is a cohort) before or after the title.
_LEAD_REQ = re.compile(r"^#?\s*(?!(?:19|20)\d\d\b)[a-z]{0,4}[-#]?\d{4,}[a-z]?(?:\s*[:\-–|]\s*|\s+)")
_TAIL_REQ = re.compile(r"(?:\s*[-:#|,]\s*|\s+)(?:(?:req(?:uisition)?|job|id|jr|r)\s*[#:.-]?\s*)?#?"
                       r"(?!(?:19|20)\d\d$)(?:\d\d-\d{4,}|[a-z]{0,3}\d{4,})\s*$")
_TRIM = " .-–—|:,#"


def title_key(title: str) -> str:
    """The title as `find_original` compares it: `normalize_title`'s noise removed, plus abbreviations and Roman
    numerals spelled one way and a work mode or requisition number dropped (see above)."""
    return _title_parts(title)[0]


def title_code(title: str) -> str:
    """The requisition number `title_key` dropped ("05357 - Equip Repair Tech" -> "05357"), or ""."""
    return _title_parts(title)[1]


_normalized = lru_cache(maxsize=1 << 16)(normalize_title)
_REQ_IN_TITLE = re.compile(r"\b(?:req|r|jr)[-#]?(\d+)\b")


@lru_cache(maxsize=1 << 16)
def _title_parts(title: str) -> tuple[str, str]:
    t = (title or "").lower().replace("&", " and ")
    # A level in brackets is part of the role: "Network Engineer (II)" and "(III)" are two openings (2026-12-12).
    t = re.sub(r"\((i{1,3}|iv|v|vi{1,3}|[1-6])\)", r" \1 ", t)
    t = re.sub(r"\(.*?\)|\[.*?\]", " ", t)  # "(Remote)", "[R12345]", "(f/m/div)"
    t = re.sub(r"\s+", " ", t).strip(" .-–—|:,")
    codes: list[str] = []

    def drop_code(m: re.Match) -> str:
        codes.append(re.sub(r"\D", "", m.group(0)))
        return " "

    t = _COPY_OF.sub("", t)
    t = _LEAD_REQ.sub(drop_code, t).strip()
    t = _LEAD_MODE.sub("", t)
    for _ in range(3):  # "Data Engineer - Hybrid - R12345"
        before = t
        t = _TAIL_REQ.sub(drop_code, t).strip(_TRIM)
        t = _MODE_SUFFIX.sub("", t).strip(_TRIM)
        t = _TAIL_MODE.sub("", t)
        if t == before:
            break
    t = _REQ_IN_TITLE.sub(drop_code, t)
    key = " ".join(_TITLE_WORDS.get(w, w) for w in re.findall(r"[a-z0-9+#]+", t))
    return key, "-".join(codes)


def shingles(text: str, k: int = 5) -> set[int]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    if len(words) < k:
        return {hash(" ".join(words))} if words else set()
    return {hash(" ".join(words[i : i + k])) for i in range(len(words) - k + 1)}


def jaccard(sa: set[int], sb: set[int]) -> float:
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def similarity(a: str, b: str) -> float:
    return jaccard(shingles(a), shingles(b))


def _loaded(session: Session, job_id: int) -> Job | None:
    """The job, with any expired attributes loaded now (inside the caller's no_autoflush).

    A copy in the session may have been expired by a bulk UPDATE; reading it later, outside no_autoflush,
    would autoflush a half-built job. Only expired attributes are reloaded, so unsaved changes stay.
    """
    job = session.get(Job, job_id)
    expired = inspect(job).expired_attributes if job is not None else ()
    if expired:
        session.refresh(job, attribute_names=list(expired))
    return job


def find_original(
    session: Session,
    company_key: str,
    title: str,
    location: str,
    description: str,
    now: datetime,
    window_days: int,
    same_poll_ids: set[int] = frozenset(),
    company_id: int | None = None,
    titles: dict | None = None,
    url: str = "",
    aggregator: bool = False,
) -> Job | None:
    """Find an earlier job this one repeats, from any source.

    A match is a job at the same employer (by normalized name, so a company's own board and an
    aggregator listing match each other) that has the same normalized title and location
    (fingerprint), or the same title (`title_key`) with a near-identical description, and that is still open
    or closed within the window. Jobs added in the same poll are skipped, since a company opening
    several identical roles at once isn't reposting them.
    """
    if not company_key:
        return None
    cutoff = now - timedelta(days=window_days)
    fp = fingerprint(company_key, title, location)
    recent = or_(Job.closed_at.is_(None), Job.closed_at >= cutoff)
    # Same-poll jobs are skipped in Python: as a NOT IN list in the SQL, a big first scan (JazzHR: ~110k
    # jobs) sent ever longer queries and saving slowed quadratically.
    # By fingerprint alone (it already includes company_key), through ix_jobs_fingerprint, and ids first: with
    # company_key in the WHERE, SQLite walked the employer's index and read every recent job's row, and the full
    # rows of every match (up to 890 per fingerprint) were loaded to take the first (2026-11-11 profile).
    my_code = title_code(title)
    if not my_code:
        same_fp_id = next((job_id for job_id in session.scalars(
            select(Job.id).where(Job.fingerprint == fp, recent).order_by(Job.first_seen_at)
        ) if job_id not in same_poll_ids), None)
        if same_fp_id is not None:
            return _loaded(session, same_fp_id)
    else:
        # The fingerprint ignores a requisition number ("| Req#4801"), so another open requisition on the same
        # platform in the same place has the same one; those are skipped (`_other_requisition`).
        for job_id, candidate_title, closed_at in session.execute(
            select(Job.id, Job.title, Job.closed_at).where(Job.fingerprint == fp, recent).order_by(Job.first_seen_at)
        ):
            if job_id in same_poll_ids:
                continue
            candidate = _loaded(session, job_id)
            if candidate is None:
                continue
            if closed_at is None and _other_requisition(session, my_code, title_code(candidate_title or ""),
                                                        company_id, candidate):
                continue
            return candidate

    # Titles first (a narrow select), descriptions only for the few with the same title: loading every
    # recent job's description at a big employer for each new job was quadratic too.
    # `titles` (one dict per save, from process_company) keeps each employer's
    # {title_key: [(id, board id, still open, requisition number)]}
    # for the rest of the save: built per new job, it read every recent job at a big employer for each one,
    # and the slow lane's worker spent most of its time here (2026-11-11 profile: ~35 boards saved a minute).
    by_title = titles.get(company_key) if titles is not None else None
    if by_title is None:
        by_title = {}
        # Index-only through ix_jobs_company_titles (every selected column is in it).
        for job_id, candidate_title, board_id, closed_at in session.execute(
            select(Job.id, Job.title, Job.company_id, Job.closed_at)
            .where(Job.company_key == company_key, recent, Job.first_seen_at >= cutoff)
        ):
            key, code = _title_parts(candidate_title)
            by_title.setdefault(key, []).append((job_id, board_id, closed_at is None, code))
        if titles is not None:
            titles[company_key] = by_title
    from app.sources import ADAPTERS

    key = _title_parts(title)[0]
    if not description.strip():
        # Nothing to compare a description with: only another source's open copy with the same apply link or city
        # can match. Those are read once per save and title (link and place only, never the job row with its
        # description) and matched in memory: loading each candidate in full for each new job was quadratic,
        # and Dollar Tree's first Phenom scan (thousands of same-title store jobs also open on Workday) kept the
        # slow lane saving one board for hours (2026-11-17 profile: all its time in `_loaded`).
        codes = {job_id: code for job_id, _, _, code in by_title.get(key, ())}
        for job_id in _same_posting_ids(session, titles, company_key, key, by_title, company_id,
                                        same_poll_ids, url, location):
            candidate = _loaded(session, job_id)
            if candidate is None:
                continue
            if _other_requisition(session, my_code, codes.get(job_id), company_id, candidate):
                continue
            return candidate
        return None

    mine = shingles(description)  # once, not once per candidate
    for job_id, board_id, still_open, code in by_title.get(key, ()):
        # The same role, still open on the same board, in another place is a separate opening (a chain
        # hiring a store manager in Seattle and in San Francisco), not a repost: the city matters. Skipped
        # before loading the job: 500 open "Store Associate" jobs were each read with their descriptions.
        if job_id in same_poll_ids or (company_id is not None and board_id == company_id and still_open):
            continue
        candidate = _loaded(session, job_id)
        if candidate is None:
            continue
        here = None  # same_posting(...), worked out only when a rule needs it

        def at_same_place() -> bool:
            nonlocal here
            if here is None:
                here = same_posting(url, location, candidate.url, candidate.location)
            return here

        def same_place() -> bool:  # also the same location text the place parser can't read ("United States, Remote")
            return at_same_place() or (normalize_location(location or "") or "-") == normalize_location(candidate.location or "")

        if still_open and _other_requisition(session, my_code, code, company_id, candidate):
            continue
        if my_code and code and my_code != code and not same_place():
            # A closed one in the same place may be a repost under a new number. "12347 - Equip Repair Tech" in
            # Alexandria, "05357 - Equip Repair Tech" in Fredericksburg: two openings, however alike the text.
            continue
        if (board_id == company_id and _normalized(candidate.title or "") != _normalized(title)
                and not same_place()):
            # Found only through title_key, on the same board, somewhere else: "3574 - Data Center IT Infrastructure
            # Technician" in Ashburn after one in Hillsboro closed, "Senior Solutions Engineer" in London after
            # "Sr. Solutions Engineer" in Bengaluru. Another site's opening, so the key doesn't stretch that far.
            continue
        score = jaccard(mine, shingles(candidate.description or ""))
        if score >= SIMILARITY_THRESHOLD:
            return candidate
        if board_id != company_id and score >= CROSS_SOURCE_SIMILARITY and same_place():
            return candidate  # the same posting on another of the employer's sources, in its own wrapping
        # The same role still open on another source, where the descriptions can't be compared: an aggregator's
        # copy (SimplifyJobs keeps a stub, Google Jobs a rewrite) of a job on the employer's own board, or a job
        # saved without its description. The same apply link or the same city makes it the same posting. Two of
        # the employer's own boards with full descriptions still need near-identical text (above).
        if still_open and board_id != company_id:
            other_aggregator = getattr(ADAPTERS.get(candidate.company.ats), "aggregator", False)
            short = (len(description.strip()) < SHORT_DESCRIPTION
                     or len((candidate.description or "").strip()) < SHORT_DESCRIPTION)
            if (aggregator or other_aggregator or short) and at_same_place():
                return candidate
    return None


def _other_requisition(session, my_code: str, code: str | None, company_id, candidate: Job) -> bool:
    """Two different open requisition numbers on the same platform are two openings, even in one place: an
    employer with two Jobvite boards lists "Req#4806" and "Req#4807" in Germantown under one title (2026-12-12).
    Across platforms the numbers may come from different systems (Oracle's and Radancy's), so they don't decide."""
    if not (my_code and code and my_code != code) or company_id is None:
        return False
    mine = session.get(Company, company_id)
    return mine is not None and candidate.company is not None and mine.ats == candidate.company.ats


def _same_posting_ids(session, titles, company_key, key, by_title, company_id, same_poll_ids, url, location):
    """Ids of still-open same-title jobs on other sources that `same_posting` matches, in `by_title` order.

    The candidates' (url_key, places) are read once and kept in `titles` (keyed by a tuple, so they never clash
    with an employer's key) for the rest of the save."""
    cache_key = ("postings", company_key, key, company_id)
    cached = titles.get(cache_key) if titles is not None else None
    if cached is None:
        ids = [job_id for job_id, board_id, still_open, _ in by_title.get(key, ())
               if still_open and board_id != company_id]
        info: dict[int, tuple[str, set]] = {}
        for i in range(0, len(ids), 500):
            for job_id, job_url, job_location in session.execute(
                select(Job.id, Job.url, Job.location).where(Job.id.in_(ids[i:i + 500]))
            ):
                info[job_id] = (url_key(job_url), _places(job_location))
        cached = [(job_id, *info[job_id]) for job_id in ids if job_id in info]
        if titles is not None:
            titles[cache_key] = cached
    mine_url, mine_places = url_key(url), _places(location)
    return [job_id for job_id, their_url, their_places in cached
            if job_id not in same_poll_ids and ((mine_url and mine_url == their_url) or (mine_places & their_places))]
