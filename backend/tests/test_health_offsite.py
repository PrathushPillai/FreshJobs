"""The off-site backup line of the health check (2026-12-16)."""

import json
from datetime import datetime, timezone

from app import health

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def test_offsite_backup_states(tmp_path):
    (tmp_path / "backups").mkdir()
    assert "not set up" in health.check_offsite(tmp_path, NOW).detail
    (tmp_path / "backup-bucket").write_text("gs://example-bucket")
    assert health.check_offsite(tmp_path, NOW).level == "warn"  # set up, nothing uploaded yet
    record = {"ok": True, "at": NOW.timestamp() - 3 * 3600, "file": "jobs-20261217.db.gz", "bytes": 3 * 1024**3,
              "seconds": 90}
    (tmp_path / "backups" / "offsite.json").write_text(json.dumps(record))
    check = health.check_offsite(tmp_path, NOW)
    assert check.level == "ok" and "3 h ago" in check.detail
    record.update(at=NOW.timestamp() - 40 * 3600)
    (tmp_path / "backups" / "offsite.json").write_text(json.dumps(record))
    assert health.check_offsite(tmp_path, NOW).level == "warn"  # a day and more without a fresh copy
    (tmp_path / "backups" / "offsite.json").write_text(json.dumps({"ok": False, "at": NOW.timestamp(),
                                                                   "error": "403 Forbidden"}))
    assert "403" in health.check_offsite(tmp_path, NOW).detail
