from datetime import date, datetime, timezone

from sqlalchemy import (JSON, Boolean, Date, Float, ForeignKey, Index, Integer, LargeBinary, String, Text,
                        UniqueConstraint, text)
from sqlalchemy import DateTime as _DateTime
from sqlalchemy.types import TypeDecorator
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class DateTime(TypeDecorator):
    """Stores UTC and always returns timezone-aware datetimes (SQLite drops the timezone otherwise)."""

    impl = _DateTime
    cache_ok = True

    def __init__(self, timezone: bool = True):
        super().__init__(timezone=timezone)

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value


class Company(Base):
    __tablename__ = "companies"
    __table_args__ = (UniqueConstraint("ats", "slug"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    ats: Mapped[str] = mapped_column(String(32))  # greenhouse | lever | ashby | ...
    slug: Mapped[str] = mapped_column(String(200))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status: Mapped[str | None] = mapped_column(String(300))  # "ok (42 jobs)" or the error
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # last successful fetch
    poll_count: Mapped[int] = mapped_column(Integer, default=0)
    # People the source names as hiring (YC founders: name, role, linkedin, twitter), from NormalizedJob.people.
    people: Mapped[list | None] = mapped_column(JSON, nullable=True)
    fail_streak: Mapped[int] = mapped_column(Integer, default=0)  # failed polls in a row (poller.DEAD_BOARD_FAILS)

    jobs: Mapped[list["Job"]] = relationship(back_populates="company")


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("company_id", "external_id"),
        # ix_jobs_feed_v2 (closed_at, is_repost, no_sponsor, title, company_name, ...) was dropped on 2026-12-11
        # (db._OBSOLETE_INDEXES): 804 MB written on every insert, and no Feed plan read it since titles are
        # searched through jobs_fts and pages walk the sort indexes below.
        # The feed's two main sorts ("newest found", "most recently posted") read these in order and stop
        # after a page, instead of sorting every open job (~800k) on each request. no_sponsor comes after the
        # sort column: no-sponsorship jobs are shown by default, and with it before the sort column the
        # walk only worked while they were hidden ("All jobs" took 2.7 s instead of 0.02 s).
        Index("ix_jobs_by_found_v2", "closed_at", "is_repost", "first_seen_at", "listed_at", "no_sponsor", "remote",
              "exp_level", "min_years", "h1b_filings", "role_match", "everify", "everify_text", "it_role"),
        Index("ix_jobs_company_described", "company_id", "described", "closed_at"),
        # Everything a poll's save step reads about a board's existing jobs (poller.process_company), so it never
        # reads the job rows: the columns after `description` sit past its overflow pages, and loading full rows
        # was 95% of a save (2026-11-10).
        Index("ix_jobs_company_sync", "company_id", "external_id", "last_seen_at", "missed_polls", "closed_at",
              "described"),
        # The repost check's read of an employer's recent titles (dedupe.find_original), index-only: through
        # ix_jobs_company_key it read each job's row, up to 4.5 s cold for Amazon, once per save with new jobs.
        Index("ix_jobs_company_titles", "company_key", "first_seen_at", "closed_at", "company_id", "title"),
        # Keyed by id: a search that starts from its full-text matches checks each job's filters here
        # instead of reading the job's row (whose description comes before these columns).
        Index("ix_jobs_id_feed", "id", "closed_at", "is_repost", "no_sponsor", "listed_at", "first_seen_at", "remote",
              "exp_level", "min_years", "h1b_filings", "role_match", "it_role"),
        # "Company A-Z" and "Most H-1B filings" sorts (each was a sort of every open job: 21 s and 4 s).
        Index("ix_jobs_by_company", "closed_at", "is_repost", "company_name", "first_seen_at", "listed_at", "no_sponsor",
              "remote", "exp_level", "min_years", "h1b_filings", "role_match", "it_role"),
        Index("ix_jobs_by_sponsor", "closed_at", "is_repost", "h1b_filings", "first_seen_at", "listed_at", "no_sponsor",
              "remote", "exp_level", "min_years", "role_match", "it_role"),
        Index("ix_jobs_by_listed_v2", "closed_at", "is_repost", "listed_at", "first_seen_at", "no_sponsor", "remote",
              "exp_level", "min_years", "h1b_filings", "role_match", "everify", "everify_text", "it_role"),
        # Open jobs with an apply-by date, for the hourly deadline close (poller.close_past_deadline), index-only.
        # Partial, so it holds only the jobs that carry one; building it still reads the table once at the first start.
        Index("ix_jobs_open_deadline", "valid_through", "company_id", "closed_at",
              sqlite_where=text("closed_at IS NULL AND valid_through IS NOT NULL")),
        # Jobs that state pay, by yearly pay: a range read gives the ids (rowid in the entry), index-only.
        Index("ix_jobs_pay_year", "pay_year", sqlite_where=text("pay_year IS NOT NULL")),
        # Open consultancy and staffing jobs (~200k), for the Feed's "hide consultancies & staffing" (on by default
        # since 2026-12-17): a correlated NOT EXISTS on it costs ~1 ms a page; reading employer_kind from each row
        # (it sits past the description) took over 2 minutes for one entry-level page.
        Index("ix_jobs_staffing", "employer_kind",
              sqlite_where=text("employer_kind IN ('consultancy', 'staffing') AND closed_at IS NULL")),
        # "Highest pay" sort: walked like the feed's sort indexes, but holds only jobs that state pay (partial).
        Index("ix_jobs_by_pay", "closed_at", "is_repost", "pay_year", "first_seen_at", "listed_at", "no_sponsor",
              "remote", "exp_level", "min_years", "h1b_filings", "role_match", "it_role",
              sqlite_where=text("pay_year IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"))  # indexed by ix_jobs_company_sync & co.
    external_id: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(400))
    # The employer. Equals company.name for single-company boards; aggregators (Adzuna, ...) set it per job.
    company_name: Mapped[str | None] = mapped_column(String(200), index=True)
    company_key: Mapped[str | None] = mapped_column(String(200), index=True)  # normalized, for cross-source dedupe
    location: Mapped[str] = mapped_column(String(400), default="")
    remote: Mapped[bool] = mapped_column(Boolean, default=False)
    url: Mapped[str] = mapped_column(String(1000))
    # The description lives in job_texts (JobText), read through the `description` property below: in the jobs
    # row its ~5 KB put every later column past overflow pages, so reading any of them meant reading the
    # description (2026-12-17; moved by scripts/move_descriptions.py).
    # Whether description is non-empty, so "which jobs still need details" never reads the descriptions
    # themselves (that took 3 minutes per poll). Set by poller.apply_flags; NULL until backfilled.
    described: Mapped[bool | None] = mapped_column(Boolean)
    department: Mapped[str] = mapped_column(String(200), default="")
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # as reported by the ATS

    # Our own timeline: first_seen_at is the "freshness" clock we trust.
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    # Best estimate of when the job went live (pipeline/normalize.listed_at): the source's timestamp when it
    # has one, our detection time when the source only gives a date. "Date posted" filters/sorts use this.
    listed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when listed_at is only a window start: the job went live between listed_at and listed_until
    # (caught after a gap in checking, e.g. the server was off). listed_earliest is the input to that.
    listed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    listed_earliest: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Last time its apply page was opened to see if it's still open (pipeline/liveness.py).
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    missed_polls: Mapped[int] = mapped_column(Integer, default=0)
    # The posting's own apply-by date (schema.org validThrough, an ATS's close date; sources.base.parse_deadline:
    # a calendar day is noon UTC of that day). Jobs past it close (poller.close_past_deadline) unless a complete,
    # working board still lists them; those show "Apply by" with the date passed.
    valid_through: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Derived flags
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    is_repost: Mapped[bool] = mapped_column(Boolean, default=False)
    repost_of_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"))
    no_sponsor: Mapped[bool] = mapped_column(Boolean, default=False)
    # What the description says about F-1 students (pipeline/sponsorship.student_visa_signal):
    # "welcome" (OPT/CPT/STEM OPT candidates accepted), "excluded" (OPT/CPT ruled out), or None (not mentioned).
    student_visa: Mapped[str | None] = mapped_column(String(10))
    everify_text: Mapped[bool] = mapped_column(Boolean, default=False)  # the description says the employer uses E-Verify
    # The description says it sponsors visas ("We do sponsor visas!"), and nowhere rules it out (sponsorship.says_sponsors).
    sponsors_text: Mapped[bool] = mapped_column(Boolean, default=False)
    # The employer in USCIS's E-Verify list (app/everify.py): "yes" (an account is enrolled), "ended" (all ended), None.
    everify: Mapped[str | None] = mapped_column(String(8))
    us_eligible: Mapped[bool] = mapped_column(Boolean, default=True)
    role_match: Mapped[bool] = mapped_column(Boolean, default=False)
    seniority: Mapped[str] = mapped_column(String(32), default="unknown")  # from the title: entry | mid | senior | unknown
    min_years: Mapped[int | None] = mapped_column(Integer)  # "3+ years of experience" -> 3
    exp_level: Mapped[str | None] = mapped_column(String(16), index=True)  # entry (0-2) | mid (3-5) | senior (6+) | unknown
    alerted: Mapped[bool] = mapped_column(Boolean, default=False)
    # Certified H-1B filings by this employer in the imported DOL data (None = not computed yet).
    # "consultancy", "staffing" or ""/NULL (h1b.job_employer_kind): a badge, and the opt-in hide filter.
    employer_kind: Mapped[str | None] = mapped_column(String(12), nullable=True)
    # "scam" or "mlm" (pipeline/listing_quality.listing_flag): a red badge, and the opt-in hide filter. "blast": one of
    # many copies of one posting across cities (pipeline/blasting, upkeep): an amber badge, the same hide filter.
    listing_flag: Mapped[str | None] = mapped_column(String(12), nullable=True)
    # Is it an IT job (pipeline/tech_roles.classify_job): "tech", "edge" (could be IT: kept), "other" (clearly not
    # IT: hidden from the feed and alerts by default), "kept" (a person said it's IT: never relabelled), or NULL
    # (not labelled yet: shown). FreshJobs is an IT job feed (the user, 2026-11-19). In the feed's sort indexes, so
    # hiding 78% of jobs stays index-only.
    it_role: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # The pay the posting states (2026-12-14, the user: OpenAI's Ashby page shows "$266K – $385K", the portal
    # didn't). From the ATS's own field where it has one (Ashby compensation, Lever salaryRange: pay_source "ats"),
    # else read from the description (pipeline/pay.py: "text"). In pay_period units (year, hour, month, week, day).
    pay_min: Mapped[float | None] = mapped_column(Float, nullable=True)
    pay_max: Mapped[float | None] = mapped_column(Float, nullable=True)
    pay_period: Mapped[str | None] = mapped_column(String(8), nullable=True)
    pay_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    pay_source: Mapped[str | None] = mapped_column(String(8), nullable=True)
    # The top of that pay a year (pay.per_year): the feed's "Shows pay" and minimum-pay filters read it index-only
    # through the partial ix_jobs_pay_year, never the row (pay sits past the description).
    pay_year: Mapped[float | None] = mapped_column(Float, nullable=True)
    h1b_filings: Mapped[int | None] = mapped_column(Integer)
    # Found on the very first scan of a company, so it isn't "fresh" and doesn't trigger alerts.
    baseline: Mapped[bool] = mapped_column(Boolean, default=False)

    company: Mapped[Company] = relationship(back_populates="jobs")
    events: Mapped[list["JobEvent"]] = relationship(back_populates="job", order_by="JobEvent.at")
    places: Mapped[list["JobLocation"]] = relationship(back_populates="job", cascade="all, delete-orphan")
    text_row: Mapped["JobText | None"] = relationship(cascade="all, delete-orphan", single_parent=True, uselist=False)

    @property
    def description(self) -> str:
        return self.text_row.description if self.text_row is not None else ""

    @description.setter
    def description(self, value: str | None) -> None:
        if not value:
            self.text_row = None  # the job_texts row is deleted (delete-orphan)
        elif self.text_row is not None:
            self.text_row.description = value
        else:
            self.text_row = JobText(description=value)
    applications: Mapped[list["Application"]] = relationship(back_populates="job")  # one per user tracking it


class JobLocation(Base):
    """One parsed location of a job (a job can list several)."""

    __tablename__ = "job_locations"
    __table_args__ = (
        # Covering indexes for the feed's location filters: "is this job in the US?" per job, and
        # "which jobs are in Boston?" for a city or state (see main.list_jobs).
        Index("ix_job_locations_job_place", "job_id", "country", "state", "city"),
        Index("ix_job_locations_place_job", "country", "state", "city", "job_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"))  # indexed by ix_job_locations_job_place
    city: Mapped[str | None] = mapped_column(String(120))  # place lookups: ix_job_locations_place_job
    state: Mapped[str | None] = mapped_column(String(120))  # US: two-letter code
    country: Mapped[str | None] = mapped_column(String(80))

    job: Mapped[Job] = relationship(back_populates="places")


class JobEvent(Base):
    __tablename__ = "job_events"
    # "Jobs with a repost event": a range read here, not a scan of every event (1.9M, mostly "seen").
    __table_args__ = (Index("ix_job_events_kind_job", "kind", "job_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))  # seen | closed | reopened | repost
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    detail: Mapped[str] = mapped_column(String(300), default="")

    job: Mapped[Job] = relationship(back_populates="events")


class UserPrefs(Base):
    """A user's roles ("For you") and alert settings. One row per user (app/prefs.get_prefs)."""

    __tablename__ = "user_prefs"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    include_keywords: Mapped[list] = mapped_column(JSON)
    exclude_keywords: Mapped[list] = mapped_column(JSON)
    # Alerts are opt-in: off until the user switches them on (which sends a confirmation email).
    email_alerts: Mapped[bool] = mapped_column(Boolean, default=False)
    alert_frequency: Mapped[str] = mapped_column(String(10), default="instant")  # instant (at most hourly) | hourly | daily
    alert_min_score: Mapped[int | None] = mapped_column(Integer)  # only jobs whose resume match is at least this
    # Leave out jobs whose stated pay tops out below this a year (Job.pay_year); jobs that state no pay are kept.
    alert_min_pay: Mapped[int | None] = mapped_column(Integer)
    alert_daily_cap: Mapped[int] = mapped_column(Integer, default=10)  # emails per day, at most
    last_alert_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Jobs we found after this are new for the user's next alert; moves forward with each email (and starts at
    # the moment alerts are switched on, so nobody gets a backlog).
    alert_watermark: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    alerts_sent_on: Mapped[date | None] = mapped_column(Date)  # the day alerts_sent_today counts
    # A morning email when tracked applications are due a follow-up (pipeline/reminders.py); on unless switched off.
    tracker_reminders: Mapped[bool] = mapped_column(Boolean, default=True)
    reminders_sent_on: Mapped[date | None] = mapped_column(Date)
    # The Sunday digest email (pipeline/digest.py); on unless switched off. digest_sent_on: the last one's day.
    weekly_digest: Mapped[bool] = mapped_column(Boolean, default=True)
    digest_sent_on: Mapped[date | None] = mapped_column(Date)
    alerts_sent_today: Mapped[int] = mapped_column(Integer, default=0)
    # Phone notifications (pipeline/push.py): on once a phone subscribes; jobs found after push_watermark are new.
    push_alerts: Mapped[bool] = mapped_column(Boolean, default=False)
    push_quiet_nights: Mapped[bool] = mapped_column(Boolean, default=True)  # none 11 PM-7 AM Eastern (sent at 7)
    push_watermark: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    push_sent_on: Mapped[date | None] = mapped_column(Date)
    push_sent_today: Mapped[int] = mapped_column(Integer, default=0)
    hide_no_sponsor: Mapped[bool] = mapped_column(Boolean, default=True)
    exclude_senior: Mapped[bool] = mapped_column(Boolean, default=True)
    # Learned from "Remove from my feed" (app/hidden_api.py), each only once the user accepts it in the Undo toast:
    # states whose jobs (not remote ones) leave their feed, and senior roles left out of it.
    exclude_states: Mapped[list | None] = mapped_column(JSON)
    hide_senior: Mapped[bool] = mapped_column(Boolean, default=False)


class PushSubscription(Base):
    """One browser or phone that agreed to notifications (the Push API subscription; pipeline/push.py)."""

    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    endpoint: Mapped[str] = mapped_column(String(1000), unique=True)
    p256dh: Mapped[str] = mapped_column(String(200), default="")  # kept for an encrypted payload, unused today
    auth: Mapped[str] = mapped_column(String(100), default="")
    device: Mapped[str] = mapped_column(String(120), default="")  # "Android phone", from the browser, to list it
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PushNote(Base):
    """What the next notification says: the phone is woken by an empty push and asks for the newest note."""

    __tablename__ = "push_notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(String(500), default="")
    url: Mapped[str] = mapped_column(String(300), default="/")
    # A one-job note's LinkedIn "who's posting about it" search, shown as a button on the notification.
    posts_url: Mapped[str | None] = mapped_column(String(800), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class UserProfile(Base):
    """The user's resume and what was read from it (single row for now; per user once logins exist).

    `version` goes up whenever anything that affects scores changes, so stale JobMatch rows are recomputed.
    """

    __tablename__ = "user_profile"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(300), default="")
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resume_text: Mapped[str] = mapped_column(Text, default="")
    skills: Mapped[list] = mapped_column(JSON, default=list)  # canonical names (app/matching.py SKILLS)
    years: Mapped[float | None] = mapped_column(Float)  # professional experience, editable
    degree: Mapped[str] = mapped_column(String(20), default="")  # "", "bachelors", "masters", "phd"
    target_roles: Mapped[list] = mapped_column(JSON, default=list)  # roles found in the resume (plus the prefs')
    needs_sponsorship: Mapped[bool] = mapped_column(Boolean, default=True)
    visa_status: Mapped[str] = mapped_column(String(30), default="")  # "f1_opt", "stem_opt", "h1b", "citizen_gc", ""
    opt_end: Mapped[date | None] = mapped_column(Date)
    locations: Mapped[list] = mapped_column(JSON, default=list)  # preferred US states or cities; empty = anywhere
    vector: Mapped[bytes | None] = mapped_column(LargeBinary)  # the resume's embedding (float32)
    # The uploaded file itself, so a better reader can re-read it later without a new upload. Local only.
    resume_file: Mapped[bytes | None] = mapped_column(LargeBinary)
    version: Mapped[int] = mapped_column(Integer, default=0)
    # The resume in sections (app/resume_ats.py RESUME_SCHEMA): read by the AI once, editable by the user, the
    # source of the ATS-friendly file and of every tailoring. structured_hash is the resume text it was read from.
    resume_structured: Mapped[dict | None] = mapped_column(JSON)
    structured_hash: Mapped[str] = mapped_column(String(64), default="")


class ResumeTailoring(Base):
    """A user's resume tailored to one job (the latest one per job), so reopening it costs no AI tokens."""

    __tablename__ = "resume_tailorings"
    __table_args__ = (UniqueConstraint("user_id", "job_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    job_id: Mapped[int] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    profile_hash: Mapped[str] = mapped_column(String(64), default="")
    result: Mapped[dict] = mapped_column(JSON)


class HiddenJob(Base):
    """A job a user removed from their feed ("Remove from my feed"), with why. Never shown to them again in the
    Feed, alerts, phone notifications or Apply today, until they restore it (My profile → Removed jobs)."""

    __tablename__ = "hidden_jobs"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    job_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reason: Mapped[str] = mapped_column(String(30), default="not_interested")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class HiddenEmployer(Base):
    """An employer a user never wants to see again (all its jobs, from every source: matched by company_key)."""

    __tablename__ = "hidden_employers"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    company_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    name: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Watch(Base):
    """Something a user follows for alerts (pipeline/watches.py, 2027-01-02): an employer (every new IT job it posts,
    any title; kind "employer", company_key) or a saved Feed search (kind "search", `query` = the Feed's own
    /api/jobs query string). New jobs found after `watermark` go out by email and/or to the user's phones."""

    __tablename__ = "watches"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # employer | search
    company_key: Mapped[str | None] = mapped_column(String(200))
    query: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str] = mapped_column(String(300), default="")
    email: Mapped[bool] = mapped_column(Boolean, default=True)
    push: Mapped[bool] = mapped_column(Boolean, default=True)
    watermark: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class ApplyPick(Base):
    """One job in a user's "Apply today" queue (app/apply_queue.py): picked by rules from their best fresh matches
    (or added by hand), prepared (tailored resume, cover letter, the form's questions answered), then applied to
    by the user, by the browser extension's fill, or skipped with a reason. One row per user and job."""

    __tablename__ = "apply_picks"
    __table_args__ = (UniqueConstraint("user_id", "job_id"), Index("ix_apply_picks_user_day", "user_id", "day"))

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    job_id: Mapped[int] = mapped_column(Integer, index=True)
    day: Mapped[date] = mapped_column(Date)  # the Eastern day it was picked for
    rank: Mapped[int] = mapped_column(Integer, default=0)
    added_by: Mapped[str] = mapped_column(String(10), default="rules")  # "rules" | "user"
    why: Mapped[list] = mapped_column(JSON, default=list)  # the reasons it was picked
    # new -> preparing -> ready | failed; applied / skipped are the user's (or the extension's) outcome
    status: Mapped[str] = mapped_column(String(12), default="new")
    prepared: Mapped[dict | None] = mapped_column(JSON)  # cover letter, answered questions, readiness, problems
    prepared_hash: Mapped[str] = mapped_column(String(64), default="")  # resume + answers it was prepared from
    skip_reason: Mapped[str] = mapped_column(String(40), default="")
    applied_via: Mapped[str] = mapped_column(String(20), default="")  # "self", "extension-fill", "extension-auto"
    outcome: Mapped[dict | None] = mapped_column(JSON)  # what the extension saw (filled, missing, submitted, stopped)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApplyAnswers(Base):
    """The answers a user gives on every application form (contact, links, work authorization, sponsorship,
    education, start date, pay, voluntary self-identification). Visa answers are only ever these, never AI's."""

    __tablename__ = "apply_answers"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    answers: Mapped[dict] = mapped_column(JSON, default=dict)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # saved by the user at least once
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ExtensionToken(Base):
    """A personal key for the FreshJobs browser extension (only its SHA-256 is kept). Works only on /api/ext/."""

    __tablename__ = "extension_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    label: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutreachDraft(Base):
    """AI drafts for reaching out about one job (cold email, LinkedIn note, referral ask), the latest per job,
    so reopening the job costs no AI tokens."""

    __tablename__ = "outreach_drafts"
    __table_args__ = (UniqueConstraint("user_id", "job_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    job_id: Mapped[int] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    profile_hash: Mapped[str] = mapped_column(String(64), default="")
    result: Mapped[dict] = mapped_column(JSON)


class VisaRead(Base):
    """The AI visa reader's verdict on one job (pipeline/visa_reader.py). verdict is None while its batch runs."""

    __tablename__ = "visa_reads"

    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    passage_hash: Mapped[str] = mapped_column(String(40), default="")
    model: Mapped[str] = mapped_column(String(40), default="")
    batch_id: Mapped[str | None] = mapped_column(String(80))
    verdict: Mapped[dict | None] = mapped_column(JSON)  # sponsorship, opt_cpt, us_persons_only, clearance_required, evidence
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    changed: Mapped[bool] = mapped_column(Boolean, default=False)  # it changed the job's visa flags


class JobText(Base):
    """A job's description, kept out of the jobs row (see Job.description)."""

    __tablename__ = "job_texts"

    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    description: Mapped[str] = mapped_column(Text, default="")


class JobVector(Base):
    """A job's embedding (title + the start of its description), computed once and reused for every profile."""

    __tablename__ = "job_vectors"

    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    vector: Mapped[bytes] = mapped_column(LargeBinary)  # float32, normalized
    described: Mapped[bool] = mapped_column(Boolean, default=False)  # embedded with a description, not just the title


class UnseenJob(Base):
    """An open IT job its board hasn't listed for UNSEEN_DAYS (14)+ days (pipeline/unseen.py, refreshed hourly):
    mostly Workday jobs since Workday refuses us. Best match lists them last. A table, so the feed's index walk can
    look a job up by its key instead of reading the job row (last_seen_at sits past the description)."""

    __tablename__ = "unseen_jobs"

    job_id: Mapped[int] = mapped_column(Integer, primary_key=True)


class JobMatch(Base):
    """How well one user's profile fits a job (app/matching.py score), for one profile version.

    Per user since accounts (2026-11-09); the single-user table it replaced was job_matches (kept, unused)."""

    __tablename__ = "user_job_matches"
    __table_args__ = (Index("ix_user_job_matches_score", "user_id", "profile_version", "score"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    profile_version: Mapped[int] = mapped_column(Integer)
    score: Mapped[int] = mapped_column(Integer)
    detail: Mapped[dict] = mapped_column(JSON)  # parts, matched/missing skills, notes


class User(Base):
    """An account (app/auth.py). The first one, or the one with settings.admin_email, is the admin."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)  # stored lowercased
    name: Mapped[str] = mapped_column(String(120), default="")
    password_hash: Mapped[str] = mapped_column(String(300))  # scrypt$n$r$p$salt$hash (app/auth.hash_password)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    unsubscribe_token: Mapped[str] = mapped_column(String(64), unique=True)  # one-click unsubscribe, no login
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)  # set by the admin: can't log in, gets no email
    # Second login step (app/totp.py): an authenticator-app code after the password. The secret is kept while
    # setting it up (totp_enabled false) and from then on; totp_last_step stops a code being used twice;
    # totp_recovery holds the SHA-256 of the unused one-time recovery codes, space-separated.
    totp_secret: Mapped[str | None] = mapped_column(String(64))
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    totp_last_step: Mapped[int | None] = mapped_column(Integer)
    totp_recovery: Mapped[str] = mapped_column(Text, default="")


class AuthSession(Base):
    """A logged-in browser. The cookie holds a random token; only its SHA-256 is stored."""

    __tablename__ = "auth_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # The admin viewing the portal as this user (read-only, 1 hour); user_id stays the admin (app/auth.py).
    view_as_user_id: Mapped[int | None] = mapped_column(Integer)


class AuthToken(Base):
    """A one-time link sent by email: confirm the address, or reset the password. Only its SHA-256 is stored."""

    __tablename__ = "auth_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    purpose: Mapped[str] = mapped_column(String(10))  # "verify" | "reset"
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Activity(Base):
    """Something that happened to an account, for the admin's activity log (app/activity.py). Never holds
    passwords, tokens or resume text."""

    __tablename__ = "activity"
    __table_args__ = (Index("ix_activity_user_at", "user_id", "at"), Index("ix_activity_kind_at", "kind", "at"))

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer)  # the account it's about (kept after the account is deleted)
    actor_id: Mapped[int | None] = mapped_column(Integer)  # an admin acting on someone else's account
    kind: Mapped[str] = mapped_column(String(40))
    detail: Mapped[str] = mapped_column(String(500), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")


class SupportRequest(Base):
    """A message sent through "Contact & support" (app/support.py): emailed to the admin and kept here."""

    __tablename__ = "support_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer)  # None when sent from the login screen
    email: Mapped[str] = mapped_column(String(320))  # where to reply
    name: Mapped[str] = mapped_column(String(120), default="")
    topic: Mapped[str] = mapped_column(String(20))  # question | bug | idea | account | other
    message: Mapped[str] = mapped_column(Text)
    page: Mapped[str] = mapped_column(String(200), default="")  # the tab they were on
    emailed: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(10), default="open")  # open | done


APPLICATION_STATUSES = ["saved", "applied", "assessment", "interviewing", "offer", "rejected", "withdrawn", "ghosted"]


class Application(Base):
    """A job a user is tracking. Copies the job's basics so it survives the job closing (or a manual entry)."""

    __tablename__ = "applications"
    __table_args__ = (UniqueConstraint("user_id", "job_id", name="uq_applications_user_job"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id"), index=True)
    company: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(400))
    url: Mapped[str] = mapped_column(String(1000), default="")
    location: Mapped[str] = mapped_column(String(400), default="")
    status: Mapped[str] = mapped_column(String(32), default="applied")
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str] = mapped_column(Text, default="")
    contact: Mapped[str] = mapped_column(String(400), default="")  # recruiter name / email / LinkedIn
    # When to follow up: set a week after applying, moved by the user ("Snooze"), cleared once the application ends.
    follow_up_on: Mapped[date | None] = mapped_column(Date)
    reminded_on: Mapped[date | None] = mapped_column(Date)  # the follow-up date the last reminder email was about
    # When the user last messaged someone about this job (the Reach out tab): a saved job they reached out on
    # gets follow-up reminders too.
    reached_out_on: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    job: Mapped[Job | None] = relationship(back_populates="applications")


class RecruiterCache(Base):
    """Hunter.io lookups, cached per company to save the free monthly quota."""

    __tablename__ = "recruiter_cache"

    company_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    data: Mapped[dict] = mapped_column(JSON)


class WarnNotice(Base):
    """One WARN Act layoff or closure notice an employer filed with a state (app/warn.py). Replaced per state on
    each weekly refresh; the report links each notice to the state's own list it came from."""

    __tablename__ = "warn_notices"

    id: Mapped[int] = mapped_column(primary_key=True)
    state: Mapped[str] = mapped_column(String(2), index=True)
    first_token: Mapped[str] = mapped_column(String(100), index=True)  # name_key's first word, for lookups
    name_key: Mapped[str] = mapped_column(String(300))  # h1b.name_tokens of the employer (site suffix cut off)
    alt_first: Mapped[str] = mapped_column(String(100), default="", index=True)  # the "dba" name's, if any
    alt_key: Mapped[str] = mapped_column(String(300), default="")
    company: Mapped[str] = mapped_column(String(300))  # as the state wrote it
    place: Mapped[str] = mapped_column(String(300), default="")  # city, county or address
    notice_date: Mapped[date | None] = mapped_column(Date)
    effective_date: Mapped[date | None] = mapped_column(Date)
    employees: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(80), default="")  # "Layoff Permanent", "Closure Temporary"...
    source_url: Mapped[str] = mapped_column(String(500))  # the state's file or dataset it came from


class ProbeCache(Base):
    """Company names we've already tried to find ATS boards for (auto-discovery)."""

    __tablename__ = "probe_cache"

    company_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    probed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    found: Mapped[str | None] = mapped_column(String(200))  # "greenhouse/slug" or None


class H1BSponsor(Base):
    """An employer's certified H-1B LCAs in the imported DOL disclosure file (see app/h1b.py)."""

    __tablename__ = "h1b_sponsors"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    name_key: Mapped[str] = mapped_column(String(300), index=True)  # normalized tokens, space-separated
    filings: Mapped[int] = mapped_column(Integer, index=True)
    top_titles: Mapped[list] = mapped_column(JSON, default=list)
    top_states: Mapped[list] = mapped_column(JSON, default=list)
    source: Mapped[str] = mapped_column(String(200), default="")  # file it came from
    # What kind of employer it is, from its LCAs (see h1b.employer_kind): its commonest NAICS industry code,
    # the share of filings that place the worker at another company's site (SECONDARY_ENTITY = Y), and the
    # share filed as an H-1B-dependent employer. kind is "consultancy", "staffing" or "" (a company hiring
    # for itself).
    naics: Mapped[str] = mapped_column(String(10), default="")
    client_site_share: Mapped[float | None] = mapped_column(Float)
    dependent_share: Mapped[float | None] = mapped_column(Float)
    kind: Mapped[str] = mapped_column(String(20), default="")


class USCISH1B(Base):
    """An employer's H-1B petition decisions in one fiscal year, from USCIS's H-1B Employer Data Hub (app/uscis.py)."""

    __tablename__ = "uscis_h1b"

    id: Mapped[int] = mapped_column(primary_key=True)
    first_token: Mapped[str] = mapped_column(String(100), index=True)
    name_key: Mapped[str] = mapped_column(String(300))
    name: Mapped[str] = mapped_column(String(300))
    fiscal_year: Mapped[int] = mapped_column(Integer)
    new_approvals: Mapped[int] = mapped_column(Integer, default=0)  # new employment: workers new to H-1B (new grads)
    new_denials: Mapped[int] = mapped_column(Integer, default=0)
    approvals: Mapped[int] = mapped_column(Integer, default=0)  # every kind: new, continuing, transfers, amendments
    denials: Mapped[int] = mapped_column(Integer, default=0)


class EVerifyAccount(Base):
    """One E-Verify account from USCIS's E-Verify Employer Search export (see app/everify.py)."""

    __tablename__ = "everify_accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    first_token: Mapped[str] = mapped_column(String(100), index=True)  # name_key's first word, for lookups
    name_key: Mapped[str] = mapped_column(String(300))  # h1b.name_tokens of the name, space-separated
    name: Mapped[str] = mapped_column(String(300))  # the enrolled name (or its DBA)
    open: Mapped[bool] = mapped_column(Boolean)  # enrolled now (status Open and no past termination date)
    enrolled: Mapped[date | None] = mapped_column(Date)
    terminated: Mapped[date | None] = mapped_column(Date)
    workforce: Mapped[str] = mapped_column(String(40), default="")  # "10,000 and over"


class EmployerActivity(Base):
    """New IT jobs found per employer (company_key) and day, counted as they're saved (app/employer_signals.py):
    the hiring-momentum badge compares this week with the 4 before."""

    __tablename__ = "employer_activity"

    company_key: Mapped[str] = mapped_column(String(300), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True, index=True)
    new_it: Mapped[int] = mapped_column(Integer, default=0)


class EmployerSponsorStat(Base):
    """How many of an employer's described IT postings of the last 180 days rule out sponsorship
    (pipeline/employer_sponsorship.py, rebuilt nightly; only employers at MIN_SHARE+ of MIN_DESCRIBED+ postings):
    jobs we hold no description for (Workday's refusal) get a badge from it."""

    __tablename__ = "employer_sponsor_stats"

    company_key: Mapped[str] = mapped_column(String(300), primary_key=True)
    described: Mapped[int] = mapped_column(Integer, default=0)
    rules_out: Mapped[int] = mapped_column(Integer, default=0)


class H1BRole(Base):
    """One employer's certified H-1B LCAs for one occupation (SOC code), from the same DOL file."""

    __tablename__ = "h1b_roles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name_key: Mapped[str] = mapped_column(String(300), index=True)  # H1BSponsor.name_key
    soc_code: Mapped[str] = mapped_column(String(20))  # "15-1252" (detail digits dropped)
    soc_title: Mapped[str] = mapped_column(String(200))  # "Software Developers"
    filings: Mapped[int] = mapped_column(Integer)
    median_wage: Mapped[int | None] = mapped_column(Integer)  # offered wage, annualized USD
    low_wage: Mapped[int | None] = mapped_column(Integer)  # 25th percentile
    high_wage: Mapped[int | None] = mapped_column(Integer)  # 75th percentile
    top_titles: Mapped[list] = mapped_column(JSON, default=list)  # the employer's own job titles, commonest first
    top_cities: Mapped[list] = mapped_column(JSON, default=list)  # "Seattle, WA"
    # Filings per prevailing-wage level, {"I": 3, "II": 10, ...} (h1b.level_summary; the FY2027 lottery weighs them)
    wage_levels: Mapped[dict | None] = mapped_column(JSON)


class OflcWage(Base):
    """OFLC's prevailing wages for one occupation in one wage area and wage year (app/oflc.py, 2026-12-19): the yearly
    wage of each of the four levels. The FY2027 H-1B lottery weighs a registration by the highest level the offered
    wage reaches (Level IV four entries ... Level I one). kind "alc" is All Industries, "edc" the ACWIA wages
    (colleges and affiliated research employers). Levels are None when OFLC gives none ("High Wage", "No Leveled
    Wage")."""

    __tablename__ = "oflc_wages"

    year: Mapped[str] = mapped_column(String(7), primary_key=True)  # "2026-27": July 1, 2026 to June 30, 2027
    kind: Mapped[str] = mapped_column(String(3), primary_key=True)
    area: Mapped[str] = mapped_column(String(10), primary_key=True)  # OFLC area code (MSA or nonmetro area)
    soc: Mapped[str] = mapped_column(String(7), primary_key=True)  # "15-1252"
    l1: Mapped[float | None] = mapped_column(Float)
    l2: Mapped[float | None] = mapped_column(Float)
    l3: Mapped[float | None] = mapped_column(Float)
    l4: Mapped[float | None] = mapped_column(Float)


class OflcCounty(Base):
    """Which OFLC wage area a county (or town) is in, per wage year (Geography.csv)."""

    __tablename__ = "oflc_counties"

    year: Mapped[str] = mapped_column(String(7), primary_key=True)
    state: Mapped[str] = mapped_column(String(2), primary_key=True)
    county: Mapped[str] = mapped_column(String(80), primary_key=True)  # oflc.county_key: "santa clara", "alexandria city"
    area: Mapped[str] = mapped_column(String(10))
    area_name: Mapped[str] = mapped_column(String(160))


class OflcOccupation(Base):
    """An occupation (SOC code) and its title, for the wage-level calculator (oes_soc_occs.csv)."""

    __tablename__ = "oflc_occupations"

    soc: Mapped[str] = mapped_column(String(7), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))


class OflcTitleSoc(Base):
    """The occupation employers most often file a job title under, learned from H-1B LCA filings (app/oflc.py,
    title_key strips level words): "senior data engineer ii" and "data engineer" are one key."""

    __tablename__ = "oflc_title_socs"

    title: Mapped[str] = mapped_column(String(120), primary_key=True)
    soc: Mapped[str] = mapped_column(String(7))
    filings: Mapped[int] = mapped_column(Integer, default=0)
    share: Mapped[float] = mapped_column(Float, default=0.0)  # of this title's filings under that occupation


class CityCounty(Base):
    """The county a US city is in, learned from the worksite city and county of H-1B LCA filings (app/oflc.py):
    jobs give a city and state, OFLC's wage areas are made of counties."""

    __tablename__ = "city_counties"

    state: Mapped[str] = mapped_column(String(2), primary_key=True)
    city: Mapped[str] = mapped_column(String(80), primary_key=True)  # lowercased
    county: Mapped[str] = mapped_column(String(80))  # oflc.county_key
    filings: Mapped[int] = mapped_column(Integer, default=0)
