"""Non-IT jobs keep no description (2026-12-07): new ones as they're saved (poller.drop_description_if_not_it), the
saved ones once (scripts/drop_non_it_descriptions.py). A dropped description is never fetched again by enrichment."""

import importlib.util
from datetime import timedelta
from pathlib import Path

from sqlalchemy import text

from app.models import Application, Company, Job
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from app.sources import NormalizedJob

IT_DESC = "Build reliable distributed backend systems in Python and Go, with SQL, AWS and CI/CD, for millions of users."
CARE_DESC = "Provide compassionate bedside care to patients on a busy medical-surgical unit; BLS required. " * 3


def _script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "drop_non_it_descriptions.py"
    spec = importlib.util.spec_from_file_location("drop_non_it_descriptions", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def nj(ext_id, title, description):
    return NormalizedJob(external_id=ext_id, title=title, url=f"https://x/{ext_id}", locations=["Boston, MA"],
                         description=description)


def _company(session):
    company = Company(name="Acme Health", ats="greenhouse", slug="acmehealth")
    session.add(company)
    session.flush()
    return company


def test_a_new_non_it_job_is_saved_without_its_description_but_with_its_flags(session, now):
    company, prefs = _company(session), get_prefs(session)
    nurse_desc = CARE_DESC + " Applicants must not require visa sponsorship now or in the future."
    nurse, dev = process_company(session, company, [
        nj("1", "Registered Nurse", nurse_desc), nj("2", "Software Engineer", IT_DESC)], prefs, now)
    assert nurse.it_role == "other" and nurse.description == "" and nurse.described is None
    assert nurse.no_sponsor  # derived from the description before it was dropped
    assert dev.description == IT_DESC and dev.described


def test_a_dropped_description_is_never_refilled_by_a_later_poll(session, now):
    company, prefs = _company(session), get_prefs(session)
    [nurse] = process_company(session, company, [nj("1", "Registered Nurse", CARE_DESC)], prefs, now)
    process_company(session, company, [nj("1", "Registered Nurse", CARE_DESC)], prefs, now + timedelta(minutes=5))
    session.refresh(nurse)
    assert nurse.description == "" and nurse.described is None


def test_the_script_drops_saved_non_it_descriptions_outside_for_you_and_trackers(session, now):
    company = _company(session)
    jobs = {}
    for name, it_role, role_match in [("nurse", "other", False), ("cook", "other", False), ("dev", "tech", False),
                                      ("edge", "edge", False), ("foryou", "other", True), ("kept", "kept", False)]:
        jobs[name] = Job(company=company, external_id=name, title=name, url="u", description=CARE_DESC, fingerprint=name,
                         described=True, it_role=it_role, role_match=role_match, first_seen_at=now, last_seen_at=now)
        session.add(jobs[name])
    session.flush()
    session.add(Application(job_id=jobs["cook"].id, title="cook", company="Acme Health"))
    session.commit()

    mod = _script()
    ids = mod.candidates(session)
    assert ids == [jobs["nurse"].id]  # the cook is in a tracker
    assert mod.drop(session, ids) == 1
    session.commit()
    rows = dict(session.execute(text("SELECT j.external_id, coalesce(t.description, '') FROM jobs j LEFT JOIN job_texts t ON t.job_id = j.id")).all())
    assert rows["nurse"] == "" and all(rows[k] == CARE_DESC for k in ("cook", "dev", "edge", "foryou", "kept"))


def test_the_script_reads_its_candidates_from_the_index_only(session):
    plan = " ".join(str(r[-1]) for r in session.execute(text(
        "EXPLAIN QUERY PLAN SELECT id FROM jobs INDEXED BY ix_jobs_by_found_v2 "
        "WHERE it_role = 'other' AND role_match IS NOT 1")))
    assert "COVERING INDEX ix_jobs_by_found_v2" in plan
