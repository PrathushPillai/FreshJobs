import threading
from datetime import datetime, timedelta, timezone

import pytest

from app import lanes


@pytest.fixture
def lane_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(lanes, "lanes_dir", lambda: tmp_path)
    monkeypatch.setattr(lanes, "POLL_CHECK_SECONDS", 0.01)
    return tmp_path


def test_worker_polls_and_reports(lane_dir, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "poll_on_startup", True)
    calls = []
    monkeypatch.setattr(lanes, "poll_lane", lambda lane: calls.append(lane) or {"lane": lane, "new_jobs": 3})
    lanes.serve("slow", max_polls=1)
    st = lanes.lane_status("slow")
    assert calls == ["slow"]
    assert st["polling"] is False and st["last"]["new_jobs"] == 3 and st["last"]["finished_at"]
    assert st["pid"] and st["heartbeat"]


def test_check_now_polls_the_fast_lane_before_it_is_due(lane_dir, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "poll_on_startup", False)  # not due for poll_minutes
    monkeypatch.setattr(lanes, "poll_lane", lambda lane: {"lane": lane})
    lanes.request_poll("fast")
    lanes.serve("fast", max_polls=1)  # returns only because the request started a poll
    assert lanes.lane_status("fast")["last"]["lane"] == "fast"
    assert not (lane_dir / "fast.now").exists()  # the request is used up


def test_a_failed_poll_is_reported_and_the_worker_goes_on(lane_dir, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "poll_on_startup", True)

    def boom(lane):
        raise RuntimeError("adapter bug")

    monkeypatch.setattr(lanes, "poll_lane", boom)
    lanes.serve("bulk", max_polls=1)
    assert "error" in lanes.lane_status("bulk")["last"]


def test_watch_lanes_reports_each_finished_poll_once(lane_dir):
    lanes._write_status("fast", {"polling": False, "last": {"finished_at": "old"}})
    seen, stop = [], threading.Event()
    t = threading.Thread(target=lanes.watch_lanes, args=(lambda lane, s: seen.append((lane, s["finished_at"])), stop, 0.01))
    t.start()
    try:
        lanes._write_status("fast", {"polling": False, "last": {"finished_at": "new"}})
        for _ in range(200):
            if seen:
                break
            threading.Event().wait(0.01)
    finally:
        stop.set()
        t.join()
    assert seen == [("fast", "new")]  # the poll from before the watch started isn't reported


def test_polling_flag_needs_a_recent_heartbeat(lane_dir, monkeypatch):
    from app import main
    from app.config import settings

    monkeypatch.setattr(settings, "poll_workers", True)
    (lane_dir / "fast.json").write_text(
        '{"polling": true, "heartbeat": "%s"}' % (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat())
    assert main._lane_busy("fast") is False  # a worker that died mid-poll
    lanes._write_status("fast", {"polling": True})
    assert main._lane_busy("fast") is True


def test_check_now_asks_the_worker_in_worker_mode(lane_dir, monkeypatch, session):
    from fastapi.testclient import TestClient

    from app.config import settings
    from app.main import app
    from tests.conftest import sign_up

    with TestClient(app) as client:
        sign_up(client)  # the first account is the admin
        monkeypatch.setattr(settings, "poll_workers", True)
        monkeypatch.setattr(settings, "scheduler_enabled", True)
        assert client.post("/api/poll").json() == {"started": True}
    assert (lane_dir / "fast.now").exists()


@pytest.mark.skipif(__import__("os").name != "nt", reason="the POSIX watcher follows the real parent pid")
def test_worker_notices_when_the_backend_is_gone():
    import subprocess
    import sys

    parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"])
    alive = lanes._parent_watcher(parent.pid)
    assert alive()
    parent.wait()
    assert not alive()


def test_heartbeat_continues_during_a_long_poll(lane_dir, monkeypatch):
    import json
    import time as _time

    from app.config import settings

    monkeypatch.setattr(settings, "poll_on_startup", True)
    monkeypatch.setattr(lanes, "HEARTBEAT_SECONDS", 0.02)
    beats = []

    def slow_poll(lane):
        first = json.loads((lane_dir / "slow.json").read_text())["heartbeat"]
        _time.sleep(0.2)
        beats.append((first, json.loads((lane_dir / "slow.json").read_text())))
        return {}

    monkeypatch.setattr(lanes, "poll_lane", slow_poll)
    lanes.serve("slow", max_polls=1)
    first, during = beats[0]
    assert during["polling"] is True and during["heartbeat"] > first


def test_sample_stacks_reports_where_a_busy_thread_spends_its_time():
    import threading
    import time

    from app.lanes import sample_stacks

    stop = threading.Event()

    def busy_loop():
        while not stop.is_set():
            sum(range(1000))

    t = threading.Thread(target=busy_loop)
    t.start()
    try:
        report = sample_stacks(0.3, interval=0.005)
    finally:
        stop.set()
        t.join()
    assert "samples over" in report and "busy_loop" in report


def test_only_the_fast_lane_keeps_normal_cpu_priority(monkeypatch):
    from app import lanes

    calls = []
    monkeypatch.setattr(lanes.os, "nice", lambda n: calls.append(n), raising=False)
    assert lanes.lower_priority("fast") is False
    assert [lanes.lower_priority(lane) for lane in ("slow", "bulk", "discovery")] == [True, True, True]
    assert calls == [lanes.BACKGROUND_NICE] * 3


def test_scoring_runs_at_the_lowest_cpu_priority(monkeypatch):
    from app.pipeline import scoring

    calls = []
    monkeypatch.setattr(scoring.os, "nice", lambda n: calls.append(n), raising=False)
    assert scoring.lower_priority() is True and calls == [scoring.SCORING_NICE]


def test_a_stuck_or_frozen_worker_is_judged_stuck():
    now = datetime(2026, 11, 17, 22, 0, tzinfo=timezone.utc)
    started_worker = now - timedelta(hours=5)
    beat = now.isoformat()
    running = lambda minutes: {"polling": True, "heartbeat": beat,  # noqa: E731
                               "started_at": (now - timedelta(minutes=minutes)).isoformat()}
    assert lanes.stuck_reason("slow", running(60), now, started_worker) is None  # long, but within limits
    assert "one run going for 170 min" == lanes.stuck_reason("slow", running(170), now, started_worker)
    assert lanes.stuck_reason("fast", running(45), now, started_worker)  # fast's limit is much shorter
    assert lanes.stuck_reason("slow", {**running(170), "polling": False}, now, started_worker) is None
    frozen = {"polling": False, "heartbeat": (now - timedelta(minutes=20)).isoformat()}
    assert "no heartbeat" in lanes.stuck_reason("bulk", frozen, now, started_worker)
    # A new worker hasn't written its own status yet: its predecessor's run doesn't count against it.
    assert lanes.stuck_reason("slow", running(170), now, now - timedelta(minutes=2)) is None
    assert lanes.stuck_reason("bulk", frozen, now, now - timedelta(minutes=2)) is None


def test_restarts_are_logged_for_the_health_monitor(lane_dir, monkeypatch):
    from app import health
    from app.config import settings

    monkeypatch.setattr(settings, "scheduler_enabled", True)

    now = datetime.now(timezone.utc)
    lanes.record_restart("slow", "one run going for 170 min", now - timedelta(days=8))  # dropped: over a week
    lanes.record_restart("slow", "one run going for 170 min", now - timedelta(hours=1))
    assert [e["lane"] for e in lanes.recent_restarts(now)] == ["slow"]
    one = [c for c in health.check_lanes(now) if c.name == "self-repair"]
    lanes.record_restart("slow", "one run going for 160 min", now)
    two = [c for c in health.check_lanes(now) if c.name == "self-repair"]
    assert one[0].level == "ok" and two[0].level == "warn" and "slow 2x" in two[0].detail


def test_hr_suites_poll_in_their_own_lane():
    """BambooHR, Breezy, Paylocity, Recruitee, JobDiva and Pinpoint (one host per employer) left the fast lane
    (2026-12-06), which kept hitting its deadline; the hr lane polls them at the fast lane's pace and priority."""
    from app.config import settings
    from app.sources import ADAPTERS

    assert "hr" in lanes.LANES and "hr" in lanes.WORKERS
    for ats in ("bamboohr", "breezy", "paylocity", "recruitee", "jobdiva", "pinpoint"):
        assert ADAPTERS[ats].lane == "hr", ats
    for ats in ("greenhouse", "lever", "ashby", "gem", "rippling"):
        assert ADAPTERS[ats].lane == "fast", ats
    assert lanes.lower_priority("hr") is False
    assert settings.poll_deadline_minutes["hr"] == settings.poll_deadline_minutes["fast"]


def test_workday_polls_in_its_own_lane():
    """Workday's refusals kept every slow pass at its 45-minute deadline (2026-12-06), so Workday has a lane of its
    own: the other slow-lane platforms finish their pass and start the next without waiting on it."""
    from app.config import settings
    from app.sources import ADAPTERS

    assert "workday" in lanes.LANES and "workday" in lanes.WORKERS
    assert ADAPTERS["workday"].lane == "workday"
    for ats in ("smartrecruiters", "icims", "adp", "oracle_hcm", "phenom", "radancy", "amazon", "apple"):
        assert ADAPTERS[ats].lane == "slow", ats
    assert lanes.lower_priority("workday") is True or not hasattr(lanes.os, "nice")
    assert settings.poll_deadline_minutes["workday"] == settings.poll_deadline_minutes["slow"]
    assert lanes.STUCK_MINUTES["workday"] == lanes.STUCK_MINUTES["slow"]


def test_a_worker_hands_freed_memory_back_after_each_run():
    """Workers grew from ~140 MB to 0.4-1.2 GB keeping freed memory (2026-12-17): after each run they collect and
    trim, and the poll summary records the memory before and after (None where /proc is missing)."""
    from app import lanes

    out = lanes.release_memory()
    assert set(out) == {"rss_before_mb", "rss_after_mb"}
    import sys
    if sys.platform.startswith("linux"):
        assert out["rss_after_mb"] > 0
