"""Hourly work beside discovery: real names for boards still named after their slug (from aggregator jobs
that link to them, then by asking the board), closing jobs of switched-off
sources that nobody can check any more, jobs past their own apply-by date, the AI visa reader, location blasting
(`blasting`, every 3 hours), and the next batch of Phenom careers sites
(`phenom_rollout`, only once the last batch loaded cleanly). Each part fails on its own.

Run by the discovery worker after each discovery run (lanes.run_discovery_once) and by main.run_discovery in the
old thread mode. Until 2026-11-16 it was called only from main.run_discovery, which the worker mode never uses, so
none of it ran on the server for a day: no names, no stale closing, no AI visa reads after the first three.
"""

import logging
from datetime import datetime, timezone

from app.db import SessionLocal

log = logging.getLogger(__name__)


def run() -> dict:
    from app.pipeline import ai_titles, copies, applicantpro_sites, feed_audit, blasting, board_lists, board_review, copy_boards, coverage, employer_sponsorship, staffing_review, store_boards, icims_jibe, liveness, phenom_rollout, prune, source_names, unseen, unseen_close, visa_reader
    from app.pipeline.poller import close_past_deadline, close_stale_of_disabled
    from app import warn

    out: dict = {}
    # The AI visa reader first (about 6 minutes at most), naming last: a naming run asks each Workday board for
    # its name (up to 5 requests), which took the whole first manual run (2026-11-16) and adds to Workday's rate
    # limits, so it does 100 boards an hour.
    for key, fn in (("visa_reader", lambda s: visa_reader.run_once(s)),
                    ("closed_from_disabled", lambda s: close_stale_of_disabled(s, datetime.now(timezone.utc))),
                    # jobs whose own apply-by date has passed, unless a working complete board still lists them
                    ("closed_past_deadline", lambda s: close_past_deadline(s, datetime.now(timezone.utc))),
                    # JazzHR's sitemaps keep jobs whose page is gone: read 2,000 of its open jobs' pages an hour
                    ("closed_gone_listed", lambda s: liveness.sweep_step(s)),
                    # open IT jobs their board stopped listing 14+ days ago: Best match lists them last
                    ("unseen_jobs", lambda s: unseen.refresh(s)),
                    ("phenom_rollout", lambda s: phenom_rollout.step(s)),
                    ("radancy_rollout", lambda s: phenom_rollout.step(s, platform="radancy")),
                    ("icims_to_jibe", lambda s: icims_jibe.step(s)),
                    # every 3 hours: copies of one posting in many cities get listing_flag "blast"
                    ("location_blasting", lambda s: blasting.step(s)),
                    ("named_from_aggregators", lambda s: source_names.name_from_aggregators(s)),
                    ("named", lambda s: source_names.name_some(s, limit=100)),
                    # boards whose own page gave no name: the spelling from their postings or CamelCase slug
                    ("named_from_own_jobs", lambda s: source_names.name_from_own_jobs(s, limit=300)),
                    # glued slug names ("Redlobster") get their words back from the H-1B and E-Verify lists
                    ("named_from_registries", lambda s: source_names.name_from_registries(s)),
                    # every hour: new ApplicantPro sites from the platform's own sitemap index (one request)
                    ("applicantpro_sites", lambda s: applicantpro_sites.step(s)),
                    # once a day at night: new boards on the community lists (board_lists.refresh_step)
                    ("board_lists", lambda s: board_lists.refresh_step(s)),
                    # once a week at night: own boards of employers only aggregators list (coverage.step)
                    ("aggregator_only_employers", lambda s: coverage.step(s)),
                    # once a night: the AI's second opinion on new titles the rules hid (only ever keeps jobs)
                    ("ai_titles", lambda s: ai_titles.step(s)),
                    # once a night: the AI reads the newest feed jobs and the health check names any plainly not IT
                    # or not in the US (pipeline/feed_audit; changes nothing)
                    ("feed_audit", lambda s: feed_audit.step(s)),
                    # once a night: one board tracked twice (same platform and host, same jobs): the copy goes off
                    ("copy_boards", lambda s: copy_boards.step(s)),
                    # every hour: new boards that finished their first scan, checked once by rule (board_review)
                    ("board_review", lambda s: board_review.step(s)),
                    # once a night: store/plant chains' vague titles hidden (their IT jobs stay), then the AI's
                    # staffing/consulting review of the boards with the most IT jobs (switch off, badge or clear)
                    ("store_boards", lambda s: store_boards.step(s)),
                    ("employer_sponsorship", lambda s: employer_sponsorship.step(s)),
                    ("staffing_review", lambda s: staffing_review.step(s)),
                    # once a night: jobs no source listed for 45 days closed (Workday refuses us; pipeline/unseen_close)
                    ("closed_long_unseen", lambda s: unseen_close.step(s)),
                    # every hour: a hidden copy comes back once the job it copies has closed (pipeline/copies)
                    ("copies_of_closed", lambda s: copies.step(s)),
                    # once a night, last: non-IT jobs closed 60+ days ago are deleted (pipeline/prune)
                    ("warn_notices", lambda s: warn.step(s)),
                    ("prune_closed_non_it", lambda s: prune.step(s))):
        try:
            with SessionLocal() as session:
                out[key] = fn(session)
        except Exception:
            log.exception("upkeep step %s failed", key)
            out[key] = {"error": "failed, see the log"}
    return out
