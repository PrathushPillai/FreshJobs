from datetime import datetime, timedelta, timezone

import httpx
import respx
from fastapi.testclient import TestClient

from app import live_posts
from app.main import app
from app.models import Company, Job
from tests.test_api import sign_up

NOW = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)


def post(text, handle="jane.bsky.social", name="Jane Doe", days=1, rkey="3abc"):
    return {"uri": f"at://did:plc:x/app.bsky.feed.post/{rkey}", "author": {"handle": handle, "displayName": name},
            "record": {"text": text, "createdAt": (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")}}


def test_emails_in_reads_plain_and_spelled_out_addresses():
    text = "Write to jobs@acme.io or jane [at] acme [dot] com. Not a@b."
    assert live_posts.emails_in(text) == ["jobs@acme.io", "jane@acme.com"]


def test_bluesky_keeps_people_naming_the_employer_as_hiring_role_matches_first():
    posts = [
        post("Lovely day at Widgetworks with the team", rkey="1"),  # names Widgetworks, not hiring
        post("Widgetworks is hiring a Data Engineer, DM me!", rkey="2", days=3),
        post("We're hiring at Widgetworks: backend engineers", rkey="3"),  # first person, another tech role
        post("⚡ Data Engineer at Widgetworks. Apply here: https://x", handle="techjobs.bsky.social", name="Tech Jobs", rkey="4"),
        post("Widgetworks is hiring data engineers", rkey="5", days=45),  # too old
        post("Widgetworksx is hiring data engineers", rkey="6"),  # another name
    ]
    got = live_posts.pick_posts(posts, "Widgetworks, Inc.", "Senior Data Engineer", now=NOW)
    assert [p["url"].rsplit("/", 1)[1] for p in got] == ["2", "3"]  # the bot (4) is left out
    assert got[0]["role_match"] and not got[1]["role_match"] and got[0]["profile_url"].endswith("jane.bsky.social")


def test_bots_chatter_and_far_mentions_are_left_out():
    posts = [
        post("NVIDIA IS HIRING, PAY UP TO $546K! Eight roles verified today", handle="marwyn.bsky.social", rkey="1"),
        post("Swipe & apply: Data Engineer at Nvidia", handle="anna.bsky.social", rkey="2"),
        post("Nvidia makes great chips. " + "x" * 200 + " Anyway my old company is hiring data engineers", rkey="3"),
        post("Nvidia is hiring data engineers on my team, DM me", rkey="4"),
        post("Nvidia is hiring data engineers on my team, DM me!", handle="bob.bsky.social", rkey="5"),  # same text
    ]
    got = live_posts.pick_posts(posts, "NVIDIA", "Data Engineer", now=NOW)
    assert [p["url"].rsplit("/", 1)[1] for p in got] == ["4"]


def test_a_short_one_word_name_needs_the_role_too():
    posts = [post("Ramp is hiring! Come build", rkey="1"), post("ramp up: we're hiring a backend engineer at Ramp", rkey="2")]
    got = live_posts.pick_posts(posts, "Ramp", "Backend Engineer", now=NOW)
    assert [p["url"].rsplit("/", 1)[1] for p in got] == ["2"]


@respx.mock
def test_live_posts_endpoint_gives_the_hn_poster_and_bluesky_posts(session):
    live_posts._cache.clear()
    respx.get("https://hn.algolia.com/api/v1/items/4242").mock(return_value=httpx.Response(200, json={"author": "pg_founder"}))
    respx.get(live_posts.BSKY_SEARCH).mock(return_value=httpx.Response(200, json={"posts": [
        post("Widgets Co is hiring a backend engineer, ping me", days=0)]}))
    hn = Company(name="Hacker News", ats="hackernews", slug="whoishiring")
    session.add(hn)
    session.flush()
    job = Job(company_id=hn.id, external_id="4242", title="Backend Engineer", company_name="Widgets Co",
              url="https://news.ycombinator.com/item?id=4242", fingerprint="hn4242", description="Widgets Co | Backend Engineer | Remote\nEmail hiring@widgets.co")
    session.add(job)
    session.commit()
    with TestClient(app) as c:
        sign_up(c)
        r = c.get(f"/api/jobs/{job.id}/outreach/live").json()
    assert r["hn"]["handle"] == "pg_founder" and r["hn"]["emails"] == ["hiring@widgets.co"]
    assert r["hn"]["profile_url"] == "https://news.ycombinator.com/user?id=pg_founder"
    assert len(r["bluesky"]) == 1 and r["bluesky"][0]["role_match"]


@respx.mock
def test_a_failed_bluesky_search_is_empty_and_not_remembered():
    live_posts._cache.clear()
    route = respx.get(live_posts.BSKY_SEARCH).mock(return_value=httpx.Response(500))
    assert live_posts.bluesky_posts("Acme", "Data Engineer") == []
    assert live_posts.bluesky_posts("Acme", "Data Engineer") == []
    assert route.call_count == 2


FOUNDERS = [
    {"user_id": 1, "is_active": True, "founder_bio": "Founder, CEO @ CircuitHub", "full_name": "Ada Lovelace",
     "linkedin_url": "https://www.linkedin.com/in/ada", "twitter_url": "https://x.com/ada"},
    {"user_id": 2, "is_active": True, "founder_bio": "CTO", "full_name": "Alan Turing",
     "linkedin_url": "https://evil.example/in/alan", "twitter_url": None},
    {"user_id": 3, "is_active": False, "founder_bio": "Founder", "full_name": "Left Early"},
    {"user_id": 4, "is_active": True, "full_name": "Grace Hopper",
     "founder_bio": "Co-founder of CircuitHub. Graduated at 19 and built compilers before anyone else did."},
]


def test_yc_founders_are_read_with_safe_links_only():
    from app.sources.yc import founders

    got = founders({"founders": FOUNDERS})
    assert got == [
        {"name": "Ada Lovelace", "role": "Founder, CEO", "linkedin": "https://www.linkedin.com/in/ada", "twitter": "https://x.com/ada"},
        {"name": "Alan Turing", "role": "CTO", "linkedin": None, "twitter": None},
        {"name": "Grace Hopper", "role": "Co-founder", "linkedin": None, "twitter": None},
    ]


def test_the_yc_poll_saves_founders_and_any_board_of_that_startup_shows_them(session):
    from app.pipeline.poller import process_company
    from app.prefs import get_prefs
    from app.sources.base import NormalizedJob
    from app.sources.yc import founders

    team = founders({"founders": FOUNDERS})
    yc = Company(name="CircuitHub", ats="yc", slug="circuithub")
    ashby = Company(name="CircuitHub", ats="ashby", slug="circuithub")
    session.add_all([yc, ashby])
    session.flush()
    nj = NormalizedJob(external_id="81917", title="Computer Vision Engineer", url="https://www.ycombinator.com/companies/circuithub/jobs/x",
                       description="Hiring manager: Andrew S.\n\nWe build robots.", people=team)
    [job] = process_company(session, yc, [nj], get_prefs(session), NOW)
    other = Job(company_id=ashby.id, external_id="a1", title="Backend Engineer", company_name="CircuitHub",
                url="https://jobs.ashbyhq.com/circuithub/a1", fingerprint="ash-a1")
    session.add(other)
    session.commit()
    assert yc.people == team
    t = live_posts.startup_team(session, job)
    assert t["hiring_manager"]["name"] == "Andrew S" and "CircuitHub" in t["hiring_manager"]["search"]
    assert t["founders"] == team and t["company_url"] == "https://www.ycombinator.com/companies/circuithub"
    t2 = live_posts.startup_team(session, other)
    assert t2["founders"] == team and t2["hiring_manager"] is None
