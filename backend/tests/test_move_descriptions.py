"""scripts/move_descriptions.py: descriptions leave the jobs row for job_texts (2026-12-17)."""
import importlib.util
import sqlite3
from pathlib import Path


def _script():
    path = Path(__file__).resolve().parent.parent / "scripts" / "move_descriptions.py"
    spec = importlib.util.spec_from_file_location("move_descriptions", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_descriptions_move_to_their_own_table_and_the_column_goes(tmp_path):
    db, new = tmp_path / "old.db", tmp_path / "new.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, description TEXT NOT NULL, it_role TEXT)")
    con.executemany("INSERT INTO jobs VALUES (?, ?, ?, ?)",
                    [(1, "Data Engineer", "Build pipelines " * 20, "tech"), (2, "Nurse", "", "other"),
                     (3, "Analyst", "SQL and Python " * 20, "edge")])
    con.commit()
    con.close()

    mod = _script()
    out = mod.move(str(db), str(new))
    assert out["descriptions"] == 2
    for path in (db, new):
        con = sqlite3.connect(path)
        assert "description" not in mod.columns(con, "jobs")
        assert con.execute("SELECT count(*) FROM jobs").fetchone()[0] == 3
        texts = dict(con.execute("SELECT job_id, description FROM job_texts"))
        assert set(texts) == {1, 3} and texts[1].startswith("Build pipelines")
        con.close()
    assert sqlite3.connect(new).execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert mod.move(str(db)).get("already")  # a second run changes nothing


def test_a_job_reads_and_writes_its_description_through_job_texts(session):
    from app.models import Company, Job, JobText

    co = Company(name="Acme", ats="greenhouse", slug="acme")
    session.add(co)
    session.flush()
    job = Job(company=co, external_id="1", title="Data Engineer", url="u", description="Build pipelines", fingerprint="f")
    empty = Job(company=co, external_id="2", title="Nurse", url="u", fingerprint="g")
    session.add_all([job, empty])
    session.commit()
    assert session.get(JobText, job.id).description == "Build pipelines"
    assert session.get(JobText, empty.id) is None and empty.description == ""
    job.description = ""  # blanking a description deletes its row
    session.commit()
    assert session.get(JobText, job.id) is None and job.description == ""
