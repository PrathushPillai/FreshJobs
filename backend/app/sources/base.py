import re
from abc import ABC, abstractmethod
from collections.abc import Set
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx


@dataclass
class NormalizedJob:
    """The common job format every source adapter produces."""

    external_id: str
    title: str
    url: str
    locations: list[str] = field(default_factory=list)
    remote: bool = False
    description: str = ""  # plain text
    department: str = ""
    posted_at: datetime | None = None
    # The employer. Leave empty for single-company boards (the poller uses the source's name);
    # aggregators such as Adzuna must set it on every job.
    company_name: str = ""
    # The posting's own "apply by" date (schema.org validThrough, an ATS's close date), from parse_deadline.
    valid_through: datetime | None = None
    # Pay as the ATS states it in its own fields (Ashby compensation, Lever salaryRange): min, max, period
    # (year, hour, month, week, day) and ISO currency. Descriptions are read for pay by the poller.
    pay_min: float | None = None
    pay_max: float | None = None
    pay_period: str | None = None
    pay_currency: str | None = None
    # Named people at the employer who hire, as the source publishes them (YC: the founders, with their
    # LinkedIn/X links). Saved on the source (Company.people) and shown in the Reach out tab.
    people: list[dict] | None = None

    @property
    def location(self) -> str:
        return " | ".join(loc for loc in self.locations if loc)


class Adapter(ABC):
    ats: str
    # True if a full fetch lists every open job, so a job missing from it can be closed.
    # Aggregators only return recent jobs, so they set this to False.
    complete_feed: bool = True
    # A feed that shows only the newest N jobs (JobDiva's 200): when a fetch hit the cap, jobs past it can't be
    # told apart from closed ones, so they age out after stale_days unseen, as aggregator jobs do.
    capped_ages_out: bool = False
    # True for sources listing many employers' jobs (set company_name on every job). Their employers and
    # job links are used to find company boards we don't track yet.
    aggregator: bool = False
    # True for a listing that keeps jobs whose page is gone (JazzHR's sitemaps: ~28% of listed jobs answered
    # 410, 2026-12-13). Its listing is then no proof a job is open: a closed job it still lists isn't reopened,
    # and liveness.sweep_step reads its open jobs' pages in rotation to close the gone ones.
    lists_gone_jobs: bool = False
    # Minimum minutes between polls of one source (rate limits / provider etiquette). 0 = every poll.
    min_interval_minutes: int = 0

    def interval_for(self, slug: str) -> int:
        """Minimum minutes between polls of this source; a platform may let one source set its own (JSearch)."""
        return self.min_interval_minutes
    # Minutes between checks of a board with no open jobs in the bulk lane (None = settings.idle_poll_minutes).
    empty_interval_minutes: int | None = None
    # True: this platform's interval grows with how long a board has been quiet (poller.QUIET_FACTORS: x1 if it
    # posted within a day, x2 within a week, else x4), even while settings.activity_pacing is off. For a platform
    # whose own pace can't cover every board at its interval (Paylocity, 2026-12-09).
    paced_by_activity: bool = False
    # With paced_by_activity: the factor for a board quiet for over a week (None = poller.QUIET_FACTOR, x4).
    quiet_factor: int | None = None
    # Polls between full scans. Adapters that can cheaply fetch just the newest jobs (e.g. Workday)
    # do a partial scan most polls and a full scan every `full_scan_every` polls.
    full_scan_every: int = 1

    # "slow" sources (one request per job, minutes per board) poll in their own lane so they never
    # delay the fast boards. See poller.poll_once(lane=...).
    lane: str = "fast"
    # Fetches of this ATS at once (None = settings.poll_concurrency). Low for providers that rate-limit per IP.
    max_concurrency: int | None = None
    # False for platforms that are added only by hand or by their own rollout (Jibe sites often front an iCIMS
    # board we already track): harvesting, discovery and the GitHub lists then never add one on their own.
    auto_add: bool = True

    def last_fetch_complete(self, slug: str) -> bool:
        """False if the last full fetch of this slug was truncated (e.g. a result cap), so nothing may be closed."""
        return True

    def ages_out(self, slug: str) -> bool:
        """True if jobs this source didn't list are closed only after stale_days unseen (capped_ages_out, or a
        last fetch that hit a cap: iCIMS portals past MAX_PAGES)."""
        return self.capped_ages_out

    def id_scope(self, slug: str) -> str | None:
        """When job ids are shared by several of this platform's boards (a PageUp instance: every California State
        University campus is a code on instance 873, and a posting for several campuses is listed on each with one
        job id), the slug prefix those boards share, ending in "/". A new job whose id is open on a sibling board
        is marked a duplicate of it. None: ids belong to one board."""
        return None

    def is_configured(self) -> bool:
        """False if the adapter needs API keys that aren't set; it's then skipped."""
        return True

    @abstractmethod
    async def fetch(
        self, client: httpx.AsyncClient, slug: str, *, full: bool = True, known_ids: Set[str] = frozenset(),
        first_scan: bool = False,
    ) -> list[NormalizedJob]:
        """Return the source's current jobs.

        full: when False, the adapter may return only the newest jobs (the poller won't close anything).
        first_scan: the source has never been polled (its jobs will all be baseline).
        known_ids: external IDs already in the database. Adapters that need an extra request per job
        for its description should only make it for IDs not in this set.
        """


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def from_epoch_ms(value: int | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


_US_DATE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
# A whole or half hour in UTC is usually midnight somewhere, written in UTC: 01:00-11:00 is a day starting west of
# UTC (iCIMS and Jibe send "...T05:00:00.000Z" for US Eastern), 12:00-23:30 one starting east of it, i.e. the next
# UTC date (SuccessFactors pages: "Mon Jan 04 23:00:00 UTC 2027" is Jan 5 in Europe, "18:30" Jan 5 in India). A
# real deadline at such a time ("17:00Z") is read as a day too, so it closes up to a day late, never early.


def parse_deadline(value) -> datetime | None:
    """A posting's "apply by" date (schema.org validThrough, an ATS's close or expiry date), or None.

    Most sources mean a calendar day ("2026-12-31", or that day at 00:00 or 23:59 in some time zone): that is
    stored as noon UTC of the day, which is the same date in every US time zone, so "Apply by Dec 31" shows the
    right day, and closing waits until that day is over in the US (poller.DEADLINE_GRACE). A deadline with a real
    time of day ("2026-12-31T17:00:00-05:00") is kept as that moment. Accepts ISO strings, US "12/31/2026",
    epoch milliseconds and datetimes."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            dt = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        try:  # SuccessFactors' microdata: Java's Date.toString()
            return parse_deadline(datetime.strptime(text, "%a %b %d %H:%M:%S UTC %Y").replace(tzinfo=timezone.utc))
        except ValueError:
            pass
        if m := _US_DATE.match(text):
            text = f"{m[3]}-{int(m[1]):02d}-{int(m[2]):02d}"
        if len(text) == 10:  # a date alone
            try:
                d = datetime.fromisoformat(text)
            except ValueError:
                return None
            return datetime(d.year, d.month, d.day, 12, tzinfo=timezone.utc)
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace(" ", "T", 1))
        except ValueError:
            return None
    if (dt.hour, dt.minute) == (0, 0) or (dt.hour, dt.minute) >= (23, 59):
        return datetime(dt.year, dt.month, dt.day, 12, tzinfo=timezone.utc)  # a day, in its own time zone
    if dt.second == 0 and dt.microsecond == 0 and dt.minute in (0, 30) and not dt.utcoffset():
        day = datetime(dt.year, dt.month, dt.day, 12, tzinfo=timezone.utc)
        return day if dt.hour < 12 else day + timedelta(days=1)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
