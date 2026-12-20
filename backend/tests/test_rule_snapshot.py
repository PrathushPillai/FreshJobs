"""The rule-change check deploy.sh runs: a diff of two label snapshots of the same live jobs."""
import importlib.util
import json
from pathlib import Path

spec = importlib.util.spec_from_file_location("rule_snapshot", Path(__file__).parents[1] / "scripts" / "rule_snapshot.py")
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)


def _job(it="tech", us=True, **kw):
    base = {"it": it, "us": us, "places": "", "no_sponsor": False, "sponsors": False, "student": None, "years": None,
            "level": None, "flag": None, "pay": None, "_t": "Software Engineer", "_l": "Austin, TX"}
    return {**base, **kw}


def test_diff_lists_changes_and_stops_on_a_big_it_change(tmp_path, capsys):
    old = {str(i): _job() for i in range(60)}
    new = {str(i): _job(it="other" if i < 50 else "tech") for i in range(60)}
    (tmp_path / "o.json").write_text(json.dumps(old)); (tmp_path / "n.json").write_text(json.dumps(new))
    assert rs.diff(str(tmp_path / "o.json"), str(tmp_path / "n.json"), examples=2, limit=40) == 3
    out = capsys.readouterr().out
    assert "it: 50 jobs change" in out and "tech -> other: 50" in out and "Software Engineer | Austin, TX" in out


def test_diff_passes_small_or_no_changes(tmp_path, capsys):
    old = {str(i): _job() for i in range(10)}
    new = {**old, "3": _job(us=False)}
    (tmp_path / "o.json").write_text(json.dumps(old)); (tmp_path / "n.json").write_text(json.dumps(new))
    assert rs.diff(str(tmp_path / "o.json"), str(tmp_path / "n.json"), examples=2, limit=40) == 0
    assert "us: 1 jobs change" in capsys.readouterr().out
    assert rs.diff(str(tmp_path / "o.json"), str(tmp_path / "o.json"), examples=2, limit=40) == 0


def test_a_job_is_labelled_like_the_feed_labels_it():
    jid, label = rs._label((1, "Senior Data Engineer", "Bengaluru, Karnataka, IN", 0, "Python and SQL pipelines. " * 10))
    assert label["it"] == "tech" and label["us"] is False
