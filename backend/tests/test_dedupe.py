"""Repeats found through `dedupe.title_key` (one role written two ways) and through a copy's own wrapping on
another source (2026-12-12), and the look-alikes that must stay separate openings."""
from datetime import timedelta

import pytest

from app.models import Company
from app.pipeline.dedupe import similarity, title_code, title_key, url_key
from app.pipeline.poller import process_company
from app.prefs import get_prefs
from app.sources import NormalizedJob

# A description of 200 distinct words, and a platform's header of 60 more: 196 / 256 shingles shared, ~0.77.
BODY = " ".join(f"backend{i}" for i in range(200))
HEADER = " ".join(f"atacme{i}" for i in range(60))


def job(ext, title="Senior Software Engineer", location="Berkeley, MO", description=BODY, url=None):
    return NormalizedJob(external_id=ext, title=title, url=url or f"https://acme.example/jobs/{ext}",
                         locations=[location], description=description)


def boards(session, now, *ats):
    """The employer's sources (same name, so the same company_key), each polled once with nothing new."""
    prefs = get_prefs(session)
    made = []
    for i, a in enumerate(ats):
        c = Company(name="Acme", ats=a, slug=f"acme{i}")
        session.add(c)
        session.flush()
        process_company(session, c, [], prefs, now - timedelta(hours=1))
        made.append(c)
    return prefs, made


def close(session, company, prefs, now):
    for minutes in (5, 10):  # gone from two complete polls in a row
        process_company(session, company, [], prefs, now + timedelta(minutes=minutes))


@pytest.mark.parametrize("a,b", [
    ("Sr. Software Engineer", "Senior Software Engineer"),
    ("Software Engineer II", "Software Engineer 2"),
    ("Cash & Collateral Analyst", "Cash and Collateral Analyst"),
    ("Principal Data Engineer-Remote", "Principal Data Engineer"),
    ("Hardware Engineer Hybrid", "Hardware Engineer"),
    ("Remote Data Analyst", "Data Analyst"),
    ("Data Analyst - Remote, US", "Data Analyst"),
    ("Computer Systems Analyst-14376", "Computer Systems Analyst"),
    ("1189764: Credit Support Analyst (LSCS05)", "Credit Support Analyst"),
    ("#50405 Data Annotator", "Data Annotator"),
    ("Copy of Copy of Data Analyst", "Data Analyst"),
    ("Data Engineer - Hybrid - R12345", "Data Engineer"),
    ("Digital Software Engineer Lead Analyst VP", "Digital Software Engineer Lead Analyst Vice President"),
    ("ADAS/ADS Evaluation Engineer : 26-02620", "ADAS/ADS Evaluation Engineer"),
])
def test_title_key_matches_one_role_written_two_ways(a, b):
    assert title_key(a) == title_key(b)


@pytest.mark.parametrize("a,b", [
    ("Software Engineer 2", "Software Engineer 3"),  # levels
    ("Software Engineer I", "Software Engineer II"),
    ("Senior Software Engineer", "Software Engineer"),
    ("2026 Software Engineer Intern", "2027 Software Engineer Intern"),  # a year is a cohort, not a requisition
    ("Software Engineer - Data Platform", "Software Engineer"),  # a team
    ("Senior Manager, CRM & Personalization", "Senior Manager, Strategic Sourcing"),
    ("Team Lead, Market Operations - Omaha, NE", "Team Lead, Market Operations - Greensboro, NC"),  # a city stays
    ("Senior Project Manager - Columbus, OH", "Senior Project Manager"),
    ("Software Engineer in Test", "Software Engineer"),
    ("Engineer - Search, ML", "Engineer"),
    ("Network Engineer (II) | Req#4807", "Network Engineer (III) | Req#4806"),  # a level in brackets
])
def test_title_key_keeps_different_roles_apart(a, b):
    assert title_key(a) != title_key(b)


def test_title_code_is_the_requisition_number_the_key_dropped():
    assert title_code("12347 - Equip Repair Tech") == "12347"
    assert title_code("Computer Systems Analyst-14376") == "14376"
    assert title_code("Data Engineer - Hybrid - R12345") == "12345"
    assert title_code("2027 Software Engineer Intern") == ""
    assert title_code("Senior Software Engineer") == ""


def test_url_key_keeps_a_job_id_parameter():
    # A Greenhouse board on the employer's own site: every job is /careers/apply?gh_jid=...
    assert url_key("https://www.carvana.com/careers/apply?gh_jid=1") != url_key("https://www.carvana.com/careers/apply?gh_jid=2")
    assert url_key("https://www.carvana.com/careers/apply?utm_source=x&gh_jid=1") == url_key("https://carvana.com/careers/apply?gh_jid=1")
    assert url_key("https://jobs.ashbyhq.com/x/123/application?mobile=true") == url_key("https://jobs.ashbyhq.com/x/123")


def test_wrapped_text_measures_between_the_two_thresholds():
    # The cases below rely on this: under the 0.85 of a near-identical text, over the 0.7 of a copy's wrapping.
    assert 0.7 <= similarity(HEADER + " " + BODY, BODY) < 0.85


def test_reworded_title_reposted_after_closing_is_a_repost(session, now):
    prefs, [board] = boards(session, now, "greenhouse")
    [original] = process_company(session, board, [job("1", "Sr. Software Engineer")], prefs, now)
    close(session, board, prefs, now)
    [again] = process_company(session, board, [job("2", "Senior Software Engineer - Remote")], prefs, now + timedelta(days=3))
    assert again.is_repost and again.repost_of_id == original.id
    assert again.events[0].kind == "repost"


def test_reworded_title_on_the_same_board_in_another_city_is_its_own_opening(session, now):
    # NTT: "3574 - Data Center IT Infrastructure Technician" in Ashburn after one in Hillsboro closed.
    prefs, [board] = boards(session, now, "workday")
    process_company(session, board, [job("1", "Data Center IT Infrastructure Technician", "Hillsboro, OR")], prefs, now)
    close(session, board, prefs, now)
    [other] = process_company(session, board, [job("2", "3574 - Data Center IT Infrastructure Technician", "Ashburn, VA")],
                              prefs, now + timedelta(days=3))
    assert not other.is_repost


def test_copy_on_another_source_in_its_own_wrapping_is_a_duplicate(session, now):
    # Boeing: the Radancy page opens with its own header; Workday writes the city another way.
    prefs, [workday, radancy] = boards(session, now, "workday", "radancy")
    [original] = process_company(session, workday, [job("1", location="USA - Berkeley, MO")], prefs, now)
    [copy] = process_company(session, radancy, [job("r1", location="Berkeley, Missouri, United States",
                                                    description=HEADER + " " + BODY)], prefs, now + timedelta(hours=1))
    assert copy.is_repost and copy.repost_of_id == original.id
    assert copy.events[0].kind == "duplicate"


def test_wrapped_copy_in_another_city_is_a_separate_opening(session, now):
    prefs, [workday, radancy] = boards(session, now, "workday", "radancy")
    process_company(session, workday, [job("1", location="Berkeley, MO")], prefs, now)
    [other] = process_company(session, radancy, [job("r1", location="Seattle, WA", description=HEADER + " " + BODY)],
                              prefs, now + timedelta(hours=1))
    assert not other.is_repost


def test_reworded_text_on_the_same_board_still_needs_a_near_identical_description(session, now):
    # On one board, 0.6-0.85 was mostly another team's opening under a generic title (Google, Oracle, L3Harris).
    prefs, [board] = boards(session, now, "greenhouse")
    process_company(session, board, [job("1")], prefs, now)
    close(session, board, prefs, now)
    # The same city written another way, so the fingerprint (title + location text) doesn't decide it.
    [again] = process_company(session, board, [job("2", location="Berkeley, Missouri", description=HEADER + " " + BODY)],
                              prefs, now + timedelta(days=3))
    assert not again.is_repost


def test_different_requisition_numbers_elsewhere_are_two_openings(session, now):
    prefs, [board, other] = boards(session, now, "oracle_hcm", "radancy")
    process_company(session, board, [job("1", "05357 - Equip Repair Tech", "Fredericksburg, VA")], prefs, now)
    [second] = process_company(session, other, [job("r1", "12347 - Equip Repair Tech", "Alexandria, VA")], prefs,
                               now + timedelta(hours=1))
    assert not second.is_repost  # identical text, but another requisition in another city
    [same_city] = process_company(session, other, [job("r1", "12347 - Equip Repair Tech", "Alexandria, VA"),
                                                   job("r2", "06000 - Equip Repair Tech", "Fredericksburg, VA")],
                                  prefs, now + timedelta(hours=2))
    assert same_city.is_repost and same_city.events[0].kind == "duplicate"


def test_two_open_requisitions_on_one_platform_in_one_place_are_two_openings(session, now):
    # An employer with two Jobvite boards: "Req#4813" on one is not a copy of the open "Req#4801" on the other.
    prefs, [one, two] = boards(session, now, "jobvite", "jobvite")
    process_company(session, one, [job("1", "Senior Cyber Security Analyst | Req#4801", "Germantown, MD")], prefs, now)
    [other] = process_company(session, two, [job("2", "Senior Cyber Security Analyst | Req#4813", "Germantown, MD")],
                              prefs, now + timedelta(hours=1))
    assert not other.is_repost
    [copy] = process_company(session, two, [job("2", "Senior Cyber Security Analyst | Req#4813", "Germantown, MD"),
                                            job("3", "Senior Cyber Security Analyst | Req#4801", "Germantown, MD")],
                             prefs, now + timedelta(hours=2))
    assert copy.is_repost  # the same requisition on the second board is a copy


def test_jobs_on_an_employer_hosted_greenhouse_page_are_not_one_link(session, now):
    # carvana.com/careers/apply?gh_jid=...: before url_key kept gh_jid, a short copy matched any same-title job there.
    prefs, [board, agg] = boards(session, now, "greenhouse", "simplify")
    process_company(session, board, [job("1", "Data Analyst", "Omaha, NE", url="https://carvana.example/careers/apply?gh_jid=1")],
                    prefs, now)
    stub = job("s1", "Data Analyst", "Tempe, AZ", description="Category: Data. Terms: New grad.",
               url="https://carvana.example/careers/apply?gh_jid=2")
    [other] = process_company(session, agg, [stub], prefs, now + timedelta(hours=1), complete=False)
    assert not other.is_repost


def _recheck_module():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "recheck_repeats.py"
    spec = importlib.util.spec_from_file_location("recheck_repeats", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _as_saved_before_the_rules(session, *jobs):
    """What an older save left: not a repeat."""
    for j in jobs:
        j.is_repost, j.repost_of_id = False, None
    session.commit()


def test_recheck_marks_an_older_save_the_new_rules_catch(session, now):
    recheck = _recheck_module()
    prefs, [workday, radancy] = boards(session, now, "workday", "radancy")
    [original] = process_company(session, workday, [job("1", "Sr. Software Engineer", "USA - Berkeley, MO")], prefs, now)
    [copy] = process_company(session, radancy, [job("r1", "Senior Software Engineer", "Berkeley, Missouri, United States",
                                                    description=HEADER + " " + BODY)], prefs, now + timedelta(hours=1))
    _as_saved_before_the_rules(session, copy)
    found = recheck.recheck(session, days=14, now=now + timedelta(days=1))
    assert [(m["job"].id, m["original"].id, m["kind"]) for m in found] == [(copy.id, original.id, "duplicate")]
    recheck.apply(session, found)
    session.refresh(copy)
    assert copy.is_repost and copy.repost_of_id == original.id and copy.events[-1].kind == "duplicate"
    assert recheck.recheck(session, days=14, now=now + timedelta(days=1)) == []  # marked jobs aren't checked again


def test_recheck_judges_open_and_closed_as_they_were_at_the_save(session, now):
    # The Seattle opening came while Austin's was still open (two openings); Austin closing later changes nothing.
    recheck = _recheck_module()
    prefs, [board] = boards(session, now, "greenhouse")
    process_company(session, board, [job("1", "Software Engineer", "Austin, TX")], prefs, now)
    [seattle] = process_company(session, board, [job("1", "Software Engineer", "Austin, TX"),
                                                 job("2", "Software Engineer", "Seattle, WA")], prefs, now + timedelta(hours=1))
    assert not seattle.is_repost
    for minutes in (5, 10):  # Austin's closes
        process_company(session, board, [job("2", "Software Engineer", "Seattle, WA")], prefs,
                        now + timedelta(hours=2, minutes=minutes))
    session.commit()
    assert recheck.recheck(session, days=14, now=now + timedelta(days=1)) == []


def test_recheck_leaves_identical_openings_of_one_first_scan_alone(session, now):
    # A first scan dates jobs by their posted dates, so one poll's jobs have different first_seen_at.
    recheck = _recheck_module()
    prefs = get_prefs(session)
    board = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(board)
    session.flush()
    a, b = job("1", "Data Analyst"), job("2", "Data Analyst")
    a.posted_at, b.posted_at = now - timedelta(days=3), now - timedelta(days=2)
    jobs = process_company(session, board, [a, b], prefs, now)
    session.commit()
    assert [j.is_repost for j in jobs] == [False, False]
    assert recheck.recheck(session, days=14, now=now + timedelta(days=1)) == []
