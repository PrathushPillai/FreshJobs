"""Each person's first page read ahead after restarts and polls (app/warm_pages.py, 2026-12-16)."""

from sqlalchemy import func, select

from tests.test_api import client  # noqa: F401  (a fixture)

from app import warm_pages
from app.auth import COOKIE
from app.main import app
from app.models import AuthSession


def test_first_pages_are_remembered_and_replayed_without_leaving_a_session(client, session):  # noqa: F811
    warm_pages._memory.clear()
    warm_pages._known.clear()
    cookie = client.cookies.get(COOKIE)
    assert warm_pages.first_page("sort=posted&limit=50") and not warm_pages.first_page("sort=posted&offset=50")
    assert not warm_pages.first_page("limit=1&fresh_counts=true") and not warm_pages.first_page("limit=50&_check=7")
    warm_pages.remember(cookie, "sort=posted&limit=50")
    warm_pages.remember(cookie, "sort=posted&offset=50")  # a later page is not what opens first
    warm_pages.remember(cookie, "sort=match&limit=50")
    (entry,) = warm_pages._memory.values()
    assert entry["queries"] == ["sort=match&limit=50", "sort=posted&limit=50"]
    seen_at = entry["at"]
    sessions = session.scalar(select(func.count()).select_from(AuthSession))

    out = warm_pages.warm(app)
    assert out["pages"] == 2
    session.expire_all()
    assert session.scalar(select(func.count()).select_from(AuthSession)) == sessions  # its own session is gone
    assert warm_pages._memory[next(iter(warm_pages._memory))]["at"] == seen_at  # a replay isn't a visit


def test_people_who_stopped_visiting_are_not_warmed(client, session, monkeypatch):  # noqa: F811
    warm_pages._memory.clear()
    warm_pages._known.clear()
    warm_pages.remember(client.cookies.get(COOKIE), "sort=posted&limit=50")
    for entry in warm_pages._memory.values():
        entry["at"] -= (warm_pages.ACTIVE_DAYS + 1) * 86400
    assert warm_pages.warm(app)["pages"] == 0
