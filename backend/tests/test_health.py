"""The health monitor's alerting: who gets emailed when, and what it saves (app/health.py)."""

from datetime import datetime, timedelta, timezone

import pytest

from app import health
from app.health import Check


@pytest.fixture
def monitor(tmp_path, monkeypatch):
    """health.run() with made-up checks, a temporary health.json and a fake mailer."""
    state = {"checks": [], "sent": []}
    monkeypatch.setattr(health, "health_file", lambda: tmp_path / "health.json")
    monkeypatch.setattr(health, "run_checks", lambda previous, force: list(state["checks"]))
    monkeypatch.setattr(health, "_email", lambda subject, lines, footer: state["sent"].append((subject, lines)) or True)
    monkeypatch.setattr(health, "FAIL_GRACE_MINUTES", 0)
    return state


def test_a_failure_emails_at_once_and_only_once(monitor):
    monitor["checks"] = [Check("backend", "fail", "down"), Check("disk", "ok", "fine")]
    result = health.run()
    assert result["level"] == "fail"
    assert len(monitor["sent"]) == 1 and "backend" in monitor["sent"][0][0]
    health.run()  # still failing: no second email before REMIND_HOURS
    assert len(monitor["sent"]) == 1


def test_recovery_sends_a_back_to_normal_email(monitor):
    monitor["checks"] = [Check("backend", "fail", "down")]
    health.run()
    monitor["checks"] = [Check("backend", "ok", "fine")]
    result = health.run()
    assert result["level"] == "ok"
    assert monitor["sent"][-1][0] == "FreshJobs: back to normal"
    health.run()
    assert len(monitor["sent"]) == 2  # nothing more once it's normal


def test_a_warning_waits_for_its_grace_period(monitor):
    monitor["checks"] = [Check("job platforms", "warn", "workday failing")]
    health.run()
    assert monitor["sent"] == []
    # Pretend the warning started over an hour ago.
    data = health.json.loads(health.health_file().read_text())
    data["since"]["job platforms"] = (datetime.now(timezone.utc) - timedelta(minutes=health.WARN_GRACE_MINUTES + 1)).isoformat()
    health.health_file().write_text(health.json.dumps(data))
    health.run()
    assert len(monitor["sent"]) == 1 and "job platforms" in monitor["sent"][0][0]


def test_a_new_problem_emails_again(monitor):
    monitor["checks"] = [Check("backend", "fail", "down")]
    health.run()
    monitor["checks"] = [Check("backend", "fail", "down"), Check("backups", "fail", "none")]
    health.run()
    assert len(monitor["sent"]) == 2 and "backups" in monitor["sent"][1][0]


def test_print_mode_neither_emails_nor_saves(monitor):
    monitor["checks"] = [Check("backend", "fail", "down")]
    health.run(send=False, save=False)
    assert monitor["sent"] == [] and not health.health_file().exists()


def test_last_result_flags_a_stopped_monitor(monitor):
    assert health.last_result()["level"] == "unknown"
    monitor["checks"] = [Check("backend", "ok", "fine")]
    health.run()
    assert health.last_result()["stale"] is False
    data = health.json.loads(health.health_file().read_text())
    data["checked_at"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    health.health_file().write_text(health.json.dumps(data))
    assert health.last_result()["stale"] is True


def test_feed_quality_and_platform_checks_run_on_the_database(session):
    from app.models import Company, Job

    c = Company(name="Acme", ats="greenhouse", slug="acme", enabled=True, last_status="error: HTTP 404")
    session.add(c)
    session.flush()
    session.add(Job(company_id=c.id, external_id="1", title="Data &amp; Analyst", url="https://x/1",
                    fingerprint="f1", first_seen_at=datetime.now(timezone.utc), last_seen_at=datetime.now(timezone.utc)))
    session.commit()
    assert all(c.level == "ok" for c in health.check_feed_content(session))  # one odd title isn't a trend
    assert health.check_platforms(session)[0].level == "ok"  # one board isn't a platform


def test_admin_health_route_is_admin_only(session):
    from fastapi.testclient import TestClient

    from app.main import app
    from tests.conftest import sign_up

    with TestClient(app) as client:
        _check_admin_route(client)


def _check_admin_route(client):
    from tests.conftest import sign_up

    assert client.get("/api/admin/health").status_code == 401
    sign_up(client)  # the first account is the admin
    r = client.get("/api/admin/health")
    assert r.status_code == 200 and "checks" in r.json()


def test_a_failure_during_a_restart_waits_for_the_next_run(monitor, monkeypatch):
    monkeypatch.setattr(health, "FAIL_GRACE_MINUTES", 10)
    monitor["checks"] = [Check("backend", "fail", "down")]
    health.run()
    assert monitor["sent"] == []  # a deploy restarts the backend for minutes


def _flood_feed(session, employers: list[str], title=lambda i, employer: f"Role {i}"):
    from app.models import Company, Job

    jazz = Company(name="JazzHR (all employers)", ats="jazzhr", slug="all", enabled=True)
    session.add(jazz)
    session.flush()
    now = datetime.now(timezone.utc)
    for i, employer in enumerate(employers):
        session.add(Job(company_id=jazz.id, external_id=str(i), title=title(i, employer), url=f"https://x/{i}",
                        company_name=employer, company_key=employer.lower(), location="Austin, TX",
                        us_eligible=True, fingerprint=f"f{i}", first_seen_at=now, last_seen_at=now))
    session.commit()
    return next(c for c in health.check_feed_content(session) if c.name == "one source flooding")


def test_a_multi_employer_source_is_counted_per_employer(session):
    # JazzHR's daily batch: hundreds of jobs from one source, each from a different employer. Not a flood.
    check = _flood_feed(session, [f"Employer {i}" for i in range(300)])
    assert check.level == "ok"


def test_one_employer_flooding_through_a_multi_employer_source_is_flagged(session):
    # 60 copies of 3 roles across towns (location blasting, like AO Garcia Agency's).
    check = _flood_feed(session, ["Blaster Inc"] * 60 + [f"Employer {i}" for i in range(240)],
                        title=lambda i, e: f"Sales Rep {i % 3}" if e == "Blaster Inc" else f"Role {i}")
    assert check.level == "warn" and "Blaster Inc (via JazzHR" in check.detail and "60 of the newest 300" in check.detail


def test_a_big_employer_posting_many_different_jobs_is_not_a_flood(session):
    # Allied Universal, 2026-11-18: 303 new jobs in one check with 290 different titles.
    check = _flood_feed(session, ["Big Employer"] * 60 + [f"Employer {i}" for i in range(240)])
    assert check.level == "ok"


def test_past_the_max_share_it_is_a_flood_whatever_the_titles(session):
    check = _flood_feed(session, ["Big Employer"] * 100 + [f"Employer {i}" for i in range(200)])
    assert check.level == "warn"


def test_one_outage_is_one_alert():
    """Workday's block also makes its boards stale and its lane fall behind: one warning, not three. Since
    2026-12-06 Workday has a lane of its own, so the slow lane falling behind is its own problem."""
    checks = [Check("job platforms", "warn", "most boards failing on: workday (3,206 of 4,976)",
                    {"platforms": [["workday", 4976, 3206]]}),
              Check("platform freshness", "warn", "boards not checked for hours on: workday (59 h)",
                    {"platforms": ["workday"]}),
              Check("workday polls", "warn", "last poll finished 29 min ago: 5,100 boards, 23 errors, 52 new jobs, "
                    "4,954 cut short (the lane can't keep up)"),
              Check("slow polls", "warn", "last poll finished 29 min ago: 5,100 boards, 3 errors, 2,000 new jobs, "
                    "900 cut short (the lane can't keep up)"),
              Check("fast polls", "warn", "last poll finished 1 min ago: 19,000 boards, 1 errors, 5 new jobs, "
                    "9,000 cut short (the lane can't keep up)")]
    out = {c.name: c.level for c in health._one_alert_per_incident(checks)}
    assert out == {"job platforms": "warn", "platform freshness": "ok", "workday polls": "ok",
                   "slow polls": "warn", "fast polls": "warn"}
    other = [Check("job platforms", "warn", "x", {"platforms": [["workday", 10, 9]]}),
             Check("platform freshness", "warn", "y", {"platforms": ["workday", "greenhouse"]})]
    assert health._one_alert_per_incident(other)[1].level == "warn"  # Greenhouse going stale is its own problem


def test_a_new_boards_first_scan_is_not_a_flood(session):
    """Join Parachute, 2026-11-19: a plasma-center chain's first scan put 492 jobs (21 roles in 77 towns) at the top
    of the newest found. They were all baseline jobs: what the board already had, not a flood."""
    from app.models import Company, Job

    chain = Company(name="Chain Co", ats="pinpoint", slug="chain", enabled=True)
    session.add(chain)
    session.flush()
    now = datetime.now(timezone.utc)
    for i in range(300):
        session.add(Job(company_id=chain.id, external_id=str(i), title=f"Paramedic {i % 5}", url=f"https://c/{i}",
                        company_name="Chain Co", company_key="chain co", location="Austin, TX", us_eligible=True,
                        baseline=i < 280, fingerprint=f"c{i}", first_seen_at=now, last_seen_at=now))
    session.commit()
    check = next(c for c in health.check_feed_content(session) if c.name == "one source flooding")
    assert check.level == "ok" and "20 of the newest 300" in check.detail


def _board_jobs(session, name: str, slug: str, postings: list[tuple[str, str]], start: int = 0):
    from app.models import Company, Job

    board = Company(name=name, ats="greenhouse", slug=slug, enabled=True)
    session.add(board)
    session.flush()
    now = datetime.now(timezone.utc)
    for i, (title, place) in enumerate(postings, start):
        session.add(Job(company_id=board.id, external_id=str(i), title=title, url=f"https://{slug}/{i}",
                        company_name=name, company_key=name.lower(), location=place, us_eligible=True,
                        fingerprint=f"{slug}{i}", first_seen_at=now, last_seen_at=now))
    session.flush()
    return board


def test_one_employer_tracked_under_two_names_is_a_copy_board_warning(session):
    """Same titles in the same places on two boards with different employer names (Goldman Sachs and its code-named
    copy, 2026-12-13): the per-employer duplicates check can't see it; two firms sharing one common title can't warn."""
    postings = [("Associate, Engineering", "New York, NY"), ("Vice President, Risk", "Dallas, TX"),
                ("Analyst, Operations", "Salt Lake City, UT"), ("Software Engineer", "Seattle, WA")]
    _board_jobs(session, "Goldman Sachs", "gs", postings)
    _board_jobs(session, "Higher", "higher", postings[3:], start=100)  # another firm: one shared generic posting
    session.commit()
    check = next(c for c in health.check_feed_content(session) if c.name == "copy boards")
    assert check.level == "ok"
    copy = _board_jobs(session, "Goldmansachsgroup", "goldmansachsgroup", postings[:3], start=200)
    session.commit()
    check = next(c for c in health.check_feed_content(session) if c.name == "copy boards")
    assert check.level == "warn" and "Goldmansachsgroup" in check.detail and check.data["pairs"][0][2] == 3
    assert copy.id in check.data["pairs"][0][:2]


def test_two_staffing_agencies_posting_the_same_jobs_are_not_a_copy_board(session):
    """Agencies post their clients' jobs, often the same ones (Phoenix Business and Tekfortune, 2026-12-18): both
    are hidden by default as staffing firms, so the pair isn't one employer under two names."""
    from app.models import Job

    postings = [("Java Developer", "Dallas, TX"), ("Data Engineer", "Austin, TX"), ("QA Analyst", "Plano, TX")]
    for name, slug, start in (("Phoenix Business", "phoenix", 0), ("Tekfortune", "tekfortune", 100)):
        board = _board_jobs(session, name, slug, postings, start=start)
        session.query(Job).filter(Job.company_id == board.id).update({"employer_kind": "staffing"})
    session.commit()
    check = next(c for c in health.check_feed_content(session) if c.name == "copy boards")
    assert check.level == "ok"


def test_a_board_reopening_many_jobs_warns_and_names_it(session, monkeypatch):
    """Jobs closed by one scan and listed again by the next mean scans that miss jobs (Allied Universal's capped
    iCIMS portal: 5,424 reopens in a day). Old reopens don't count; a handful is normal."""
    from datetime import timedelta

    from app.models import JobEvent

    monkeypatch.setattr(health, "REOPEN_BOARD_WARN", 5)
    board = _board_jobs(session, "Allied Universal", "allied", [(f"Guard {i}", "Austin, TX") for i in range(8)])
    other = _board_jobs(session, "Acme", "acme", [("Analyst", "Austin, TX")], start=50)
    now = datetime.now(timezone.utc)
    jobs = list(board.jobs)
    for job in jobs:
        session.add(JobEvent(job_id=job.id, kind="reopened", at=now - timedelta(days=3)))  # before the window
    session.add(JobEvent(job_id=other.jobs[0].id, kind="reopened", at=now - timedelta(hours=1)))
    session.commit()
    check = health.check_reopens(session, now)
    assert check.level == "ok" and check.data["total"] == 1
    for job in jobs[:6]:
        session.add(JobEvent(job_id=job.id, kind="reopened", at=now - timedelta(hours=2)))
    session.commit()
    check = health.check_reopens(session, now)
    assert check.level == "warn" and check.data["total"] == 7 and "Allied Universal" in check.detail
    assert check.data["boards"][0] == [board.id, "Allied Universal", 6]


def test_a_long_one_word_slug_name_is_a_code_name_even_after_asking():
    assert health._code_name("Sanmaremployeeopenings") and health._code_name("Acadiahealthcarecareers")
    assert not health._code_name("Microsoft") and not health._code_name("Corporatecareers Aus")
    assert not health._code_name("TotalEnergiesSE")  # mixed case: someone typed it


def test_package_audit_warns_on_known_vulnerabilities_and_on_a_stale_report(tmp_path):
    import json as _json
    import os
    from datetime import datetime, timezone

    from app import health

    now = datetime.now(timezone.utc)
    assert health.check_packages(tmp_path, now).level == "ok"  # not run yet
    report = tmp_path / "pip-audit.json"
    report.write_text(_json.dumps({"dependencies": [{"name": "fastapi", "version": "1.0", "vulns": []}]}))
    assert health.check_packages(tmp_path, now).level == "ok"
    report.write_text(_json.dumps({"dependencies": [
        {"name": "jinja2", "version": "3.0", "vulns": [{"id": "GHSA-x", "fix_versions": ["3.1.5"]}]}]}))
    c = health.check_packages(tmp_path, now)
    assert c.level == "warn" and "jinja2 3.0: GHSA-x (fixed in 3.1.5)" in c.detail
    # no fixed release yet: noted, not a warning (nothing to upgrade to)
    report.write_text(_json.dumps({"dependencies": [
        {"name": "pillow", "version": "13.0.0", "vulns": [{"id": "CVE-2026-137940", "fix_versions": []}]}]}))
    c = health.check_packages(tmp_path, now)
    assert c.level == "ok" and "pillow 13.0.0: CVE-2026-137940" in c.detail
    report.write_text(_json.dumps({"dependencies": []}))
    old = now.timestamp() - 12 * 86400
    os.utime(report, (old, old))
    assert health.check_packages(tmp_path, now).level == "warn"
    (tmp_path / "pip-audit.err").write_text("pip-audit failed with exit code 2")
    assert health.check_packages(tmp_path, now).level == "warn"


def test_a_paced_lane_reaching_its_deadline_is_not_a_lane_falling_behind(monkeypatch):
    # 2026-12-19: the bulk lane (Workable, JazzHR, YC) always ends a pass at its deadline with boards left, while
    # its boards stay inside their intervals; the fast lane cutting most of its boards is still a warning.
    import app.lanes as lanes
    now = datetime.now(timezone.utc)
    beat = (now - timedelta(seconds=30)).isoformat()
    finished = (now - timedelta(minutes=5)).isoformat()
    last = {"finished_at": finished, "sources": 1000, "errors": 3, "new_jobs": 5, "cut_short": 400}
    monkeypatch.setattr(health.settings, "scheduler_enabled", True)
    monkeypatch.setattr(lanes, "lane_status", lambda lane: {"heartbeat": beat, "last": last})
    monkeypatch.setattr(lanes, "recent_restarts", lambda *a, **k: [], raising=False)
    checks = {c.name: c for c in health.check_lanes(now)}
    assert checks["bulk polls"].level == "ok"
    assert checks["fast polls"].level == "warn"
