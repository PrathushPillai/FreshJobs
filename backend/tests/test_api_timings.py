"""The API's request times and the health check's page-speed line (2026-12-16)."""

import json
import time
from datetime import datetime, timezone

from app import api_timings, health


def test_request_times_are_summarised_without_status_polls():
    api_timings._times.clear()
    for s in [0.1] * 90 + [0.5] * 6 + [4.0] * 4:
        api_timings.record("GET", "/api/jobs", "sort=posted", s)
    api_timings.record("GET", "/api/status", "", 9.0)  # every open tab asks: left out
    api_timings.record("GET", "/assets/x.js", "", 9.0)  # not the API
    out = api_timings.summary()
    assert out["count"] == 100 and out["p50"] == 0.1 and out["slow"] == 4 and out["max"] == 4.0
    assert out["slowest"][0]["request"] == "GET /api/jobs?sort=posted"
    api_timings._times.clear()


def test_old_request_times_drop_out_of_the_window():
    api_timings._times.clear()
    api_timings._times.append((time.time() - api_timings.WINDOW_SECONDS - 10, 5.0, "GET", "/api/jobs", ""))
    api_timings.record("GET", "/api/jobs", "", 0.2)
    assert api_timings.summary()["count"] == 1
    api_timings._times.clear()


def test_health_speed_line(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "data_dir", lambda: tmp_path)
    now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
    assert health.check_speed(now).level == "skip"
    base = {"at": now.timestamp(), "since": now.timestamp() - 6 * 3600, "count": 400, "p50": 0.2, "p95": 1.1,
            "max": 9.0, "slow": 2, "slowest": [{"seconds": 9.0, "at": 0, "request": "GET /api/jobs?q=x"}]}
    (tmp_path / "api_timings.json").write_text(json.dumps(base))
    check = health.check_speed(now)
    assert check.level == "ok" and "95% under 1.1 s" in check.detail and "9.0s GET /api/jobs" in check.detail
    (tmp_path / "api_timings.json").write_text(json.dumps({**base, "p95": 4.2}))
    assert health.check_speed(now).level == "warn"
    (tmp_path / "api_timings.json").write_text(json.dumps({**base, "p95": 4.2, "count": 10}))
    assert health.check_speed(now).level == "ok"  # too few requests to judge
