"""One board tracked twice (pipeline/copy_boards): the copy goes off once a night, the kept board's jobs show."""

from datetime import datetime, timedelta, timezone

from app import health
from app.models import Company, Job, JobEvent, ProbeCache
from app.pipeline import copy_boards

NIGHT = datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)
_n = [0]


def _board(session, slug, name, ats="workday", fail_streak=0):
    c = Company(name=name, ats=ats, slug=slug, enabled=True, fail_streak=fail_streak)
    session.add(c)
    session.flush()
    return c


def _jobs(session, board, ext_ids, closed=False):
    out = []
    for e in ext_ids:
        _n[0] += 1
        j = Job(company_id=board.id, external_id=e, title=f"Engineer {e}", url=f"https://x/{_n[0]}",
                company_name=board.name, company_key=board.name.lower(), location="Austin, TX", us_eligible=True,
                fingerprint=f"f{_n[0]}", first_seen_at=NIGHT, last_seen_at=NIGHT,
                closed_at=NIGHT if closed else None)
        session.add(j)
        out.append(j)
    session.flush()
    return out


def test_host_of_groups_one_tenant():
    assert copy_boards.host_of("workday", "target|wd5|targetcareers") == copy_boards.host_of(
        "workday", "target|wd5|TargetCareers")
    assert copy_boards.host_of("oracle_hcm", "jpmc.fa.oraclecloud.com|CX_1001|locationId=3") == "jpmc.fa.oraclecloud.com"
    assert copy_boards.host_of("ashby", "Talos-Trading") == copy_boards.host_of("ashby", "talos-trading")
    assert copy_boards.host_of("workday", "target|wd5|x") != copy_boards.host_of("workday", "tjx|wd1|x")


def test_a_copy_board_goes_off_and_the_kept_boards_jobs_show_again(session):
    ids = [f"R{i}" for i in range(30)]
    keep = _board(session, "target|wd5|targetcareers", "Target")
    copy = _board(session, "target|wd5|TargetCareers", "Target Enterprise, Inc.")
    kept_jobs = _jobs(session, keep, ids + ["R99"])  # one more: the copy is the smaller board
    copy_jobs = _jobs(session, copy, ids)
    # the dedupe hid the kept board's job as a copy of the newer board's
    kept_jobs[0].is_repost, kept_jobs[0].repost_of_id = True, copy_jobs[0].id
    session.add(JobEvent(job_id=kept_jobs[0].id, kind="duplicate", at=NIGHT, detail="x"))
    other = _board(session, "tjx|wd1|TJX_EXTERNAL", "TJX")
    _jobs(session, other, ids)  # same ids on another tenant: numbers collide, not a copy
    session.commit()

    out = copy_boards.step(session, now=NIGHT)
    assert out["switched_off"] == [(copy.id, keep.id, 30)]
    session.expire_all()
    assert not session.get(Company, copy.id).enabled
    assert session.get(Company, keep.id).enabled and session.get(Company, other.id).enabled
    assert all(session.get(Job, j.id).closed_at for j in copy_jobs)
    shown = session.get(Job, kept_jobs[0].id)
    assert not shown.is_repost and shown.repost_of_id is None and shown.closed_at is None
    assert "1 switched off" in session.get(ProbeCache, copy_boards.LAST).found
    assert copy_boards.step(session, now=NIGHT + timedelta(hours=1)) == "done today"


def test_a_poll_in_flight_reopening_the_copy_is_closed_again(session):
    ids = [f"R{i}" for i in range(12)]
    keep = _board(session, "acme|wd1|careers", "Acme")
    copy = _board(session, "acme|wd1|Careers", "Acme LLC")
    _jobs(session, keep, ids + ["X"])
    copy_jobs = _jobs(session, copy, ids)
    session.commit()
    copy_boards.step(session, now=NIGHT)
    session.expire_all()
    session.get(Job, copy_jobs[0].id).closed_at = None  # a poll that read the board before it went off
    session.commit()
    out = copy_boards.step(session, now=NIGHT + timedelta(hours=2))
    assert out["reclosed"] == 1
    session.expire_all()
    assert session.get(Job, copy_jobs[0].id).closed_at is not None


def test_partly_shared_boards_are_only_reported_and_failing_keepers_wait(session):
    # a US filter of a board that also lists jobs abroad: 60% shared, kept for a look
    full = _board(session, "wipro|x|all", "Wipro")
    us = _board(session, "wipro|x|us", "Wipro US")
    _jobs(session, full, [f"W{i}" for i in range(40)])
    _jobs(session, us, [f"W{i}" for i in range(12)] + [f"U{i}" for i in range(8)])
    # a full copy whose kept board is failing: left alone until it works
    good = _board(session, "acme2|wd1|careers", "Acme Two", fail_streak=3)
    dup = _board(session, "acme2|wd1|Careers", "Acme Two LLC")
    _jobs(session, good, [f"A{i}" for i in range(15)])
    _jobs(session, dup, [f"A{i}" for i in range(10)])
    session.commit()
    out = copy_boards.step(session, now=NIGHT)
    assert out["switched_off"] == []
    assert out["for_a_look"] == [(dup.id, good.id, 1.0), (us.id, full.id, 0.6)]
    session.expire_all()
    assert session.get(Company, us.id).enabled and session.get(Company, dup.id).enabled


def test_only_at_night_and_health_reports_it(session):
    assert copy_boards.step(session, now=NIGHT.replace(hour=15)) == "not the hour"
    assert health.check_copy_board_step(session, NIGHT).level == "skip"
    copy_boards.step(session, now=NIGHT)
    assert health.check_copy_board_step(session, NIGHT + timedelta(hours=1)).level == "ok"
    assert health.check_copy_board_step(session, NIGHT + timedelta(hours=60)).level == "warn"


# --- new boards reviewed after their first scan (pipeline/board_review) ---

from app.pipeline import board_review  # noqa: E402


def test_board_review_rules():
    v = board_review.verdict
    assert v([]) is None
    assert v([(True, "tech", True, 3), (True, "other", True, 40)]) is None
    assert v([(True, "edge", True, 3), (True, "other", True, 40)]) == "no US IT job"
    assert v([(False, "tech", True, 30)]) == "no US IT job"  # IT jobs, all abroad
    assert v([(False, "tech", False, 30)]) is None  # no place stated (Taleo, Avature): not known to be abroad
    assert v([(True, "tech", True, 19), (True, "other", True, 1965)]) is None  # FedEx: few, but real IT jobs
    assert v([(True, "kept", True, 1), (True, "other", True, 9)]) is None  # a person said it's IT


def test_new_boards_are_reviewed_once_after_their_first_scan(session):
    old = _board(session, "old|wd1|x", "Old Co")
    session.commit()
    assert board_review.step(session, now=NIGHT) == {"switched_off": [], "kept": 0}  # sets the watermark
    good = _board(session, "good|wd1|x", "Good Co")
    bad = _board(session, "bad|wd1|x", "Fruit Co")
    fresh = _board(session, "fresh|wd1|x", "Not Scanned Yet")
    for c in (good, bad):
        c.poll_count = 1
    old.poll_count = 1
    _jobs(session, good, ["G1"])[0].it_role = "tech"
    for j in _jobs(session, bad, ["B1", "B2"]):
        j.it_role = "other"
    _jobs(session, old, ["O1"])[0].it_role = "other"
    session.commit()
    out = board_review.step(session, now=NIGHT)
    assert out["switched_off"] == [(bad.id, "Fruit Co", "no US IT job")] and out["kept"] == 1
    session.expire_all()
    assert not session.get(Company, bad.id).enabled
    assert session.get(Company, good.id).enabled and session.get(Company, old.id).enabled
    assert session.get(Company, fresh.id).enabled
    assert all(j.closed_at for j in session.query(Job).filter(Job.company_id == bad.id))
    assert board_review.step(session, now=NIGHT) == {"switched_off": [], "kept": 0}  # each board once
    assert health.check_board_review(session, NIGHT).level == "ok"


def test_icims_copies_on_other_hosts_match_by_id_and_title(session):
    a = _board(session, "careers-steampunk.icims.com", "Steampunk", ats="icims")
    b = _board(session, "careers-sesolutions.icims.com", "Sesolutions", ats="icims")
    other = _board(session, "careers-acme.icims.com", "Acme", ats="icims")
    _jobs(session, a, [f"{i}" for i in range(15)])
    _jobs(session, b, [f"{i}" for i in range(12)])  # same ids and titles ("Engineer N"): a copy
    for j in _jobs(session, other, [f"{i}" for i in range(15)]):
        j.title = f"Nurse {j.external_id}"  # same numbers, other postings: not a copy
    session.commit()
    pairs = copy_boards.find_pairs(session)
    assert [(p["copy"], p["keep"], p["shared"]) for p in pairs] == [(b.id, a.id, 12)]


def test_names_must_agree_and_portal_names_give_way():
    agree = copy_boards.names_agree
    assert agree("Ruralking Indeedeasyapply", "Rural King") and agree("Hub Hochunk", "Ho Chunk")
    assert agree("Princeton Plasma Physics Laboratory", "Hub Princeton") and agree("Offer Ccf", "CCF")
    assert not agree("Baylor Scott & White Health", "Emerus") and not agree("QL", "PlanSys")
    assert copy_boards.portal_code("Hub Princeton") and copy_boards.portal_code("Externalcareers Ohsu")
    assert not copy_boards.portal_code("Princeton University")


def test_one_employer_on_two_platforms_under_two_names_is_a_copy(session):
    """Arcadis's Eightfold site ("Arcadis U.S., Inc.") listed the same jobs as its Oracle HCM board ("Arcadis")
    (2026-12-14): different employer keys, so the dedupe never paired them. The nightly step finds such pairs by
    title and place and switches the smaller off, like a same-platform copy."""
    ids = [f"A{i}" for i in range(30)]
    keep = _board(session, "ebcs.fa.em2.oraclecloud.com|CX_1", "Arcadis", ats="oracle_hcm")
    copy = _board(session, "arcadis|arcadis.com", "Arcadis U.S., Inc.", ats="eightfold")
    _jobs(session, keep, ids + ["A99"])
    copy_jobs = _jobs(session, copy, ids)
    # look-alike names, different jobs: not a copy
    a = _board(session, "acmerobotics", "Acme Robotics", ats="lever")
    b = _board(session, "acmefoods", "Acme Foods", ats="greenhouse")
    _jobs(session, a, [f"X{i}" for i in range(15)])
    for j in _jobs(session, b, [f"Y{i}" for i in range(15)]):
        j.title = "Line Cook " + j.external_id
    # the same jobs, but the board that would be kept is failing (Workday's block): only reported
    wd = _board(session, "acme|wd1|ext", "Acme Industries", ats="workday", fail_streak=5)
    ph = _board(session, "careers.acmeindustries.com/us/en", "Acme Industries Group Holdings", ats="phenom")
    _jobs(session, wd, [f"Z{i}" for i in range(20)] + ["Z99"])
    _jobs(session, ph, [f"Z{i}" for i in range(20)])
    session.commit()

    pairs = copy_boards.find_cross_pairs(session)
    assert {(p["copy"], p["keep"]) for p in pairs} == {(copy.id, keep.id), (ph.id, wd.id)}
    out = copy_boards.step(session, now=NIGHT)
    assert out["switched_off"] == [(copy.id, keep.id, 30)]
    assert (ph.id, wd.id, 1.0) in out["for_a_look"]
    session.expire_all()
    assert not session.get(Company, copy.id).enabled and session.get(Company, keep.id).enabled
    assert all(session.get(Job, j.id).closed_at for j in copy_jobs)
    assert session.get(Company, ph.id).enabled and session.get(Company, wd.id).enabled


def test_cross_platform_names_agree_on_a_distinctive_word_only():
    agree = copy_boards.distinctive_names_agree
    assert agree("Arcadis", "Arcadis U.S., Inc.") and agree("RAYA", "Raya App, Inc.")
    assert not agree("Alexion Pharmaceuticals, Inc.", "AstraZeneca Pharmaceuticals LP")
    assert not agree("Luna Physical Therapy", "ATI Physical Therapy")


def test_a_small_board_under_another_name_listing_the_same_global_ids_is_a_copy(session):
    # Certus' Recruitee board and its old address "americansafetycouncil" (a redirect): the same 7 offers.
    keep = _board(session, "certus", "Certus", ats="recruitee")
    copy = _board(session, "americansafetycouncil", "Americansafetycouncil", ats="recruitee")
    partial = _board(session, "otherco", "Other Co", ats="recruitee")
    _jobs(session, keep, [f"9{i}" for i in range(7)])
    _jobs(session, copy, [f"9{i}" for i in range(7)])
    _jobs(session, partial, ["90", "91", "92", "x1", "x2"])  # some shared ids, not the same list: never switched off
    session.commit()
    result = copy_boards.step(session, NIGHT)
    assert session.get(Company, copy.id).enabled is False and session.get(Company, keep.id).enabled
    assert session.get(Company, partial.id).enabled
    # Workday ids are per tenant: the same ids on two tenants are two employers' postings.
    a = _board(session, "acme|wd5|External", "Acme")
    b = _board(session, "zeta|wd1|Careers", "Zeta")
    _jobs(session, a, [f"R{i}" for i in range(12)])
    _jobs(session, b, [f"R{i}" for i in range(12)])
    session.commit()
    assert not [p for p in copy_boards.find_pairs(session) if {p["copy"], p["keep"]} == {a.id, b.id}]
    assert result


def test_a_board_named_after_its_host_is_the_copy_of_an_identical_section(session):
    ids = [f"B{i}" for i in range(30)]
    keep = _board(session, "eofe.fa.us2.oraclecloud.com|CX_1001", "BNY", ats="oracle_hcm")
    copy = _board(session, "eofe.fa.us2.oraclecloud.com|CX_3001", "Eofe.Fa.Us2.Oraclecloud", ats="oracle_hcm")
    _jobs(session, keep, ids)
    _jobs(session, copy, ids)
    session.commit()
    assert copy_boards.host_named("Eofe.Fa.Us2.Oraclecloud", "eofe.fa.us2.oraclecloud.com")
    assert not copy_boards.host_named("BNY", "eofe.fa.us2.oraclecloud.com")  # too short to tell
    out = copy_boards.step(session, now=NIGHT)
    assert out["switched_off"] == [(copy.id, keep.id, 30)]
