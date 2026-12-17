import sqlite3
import threading
import time

from sqlalchemy import create_engine

from app import db


def test_wal_checkpoint_never_stalls_on_a_long_read(tmp_path, monkeypatch):
    """A long read used to make every lane's wal_checkpoint(TRUNCATE) hold the writer lock for up to the
    120 s busy timeout, freezing every save (2026-12-16). Now it gives up within about a second, and a writer
    commits meanwhile."""
    path = tmp_path / "t.db"
    setup = sqlite3.connect(path)
    setup.execute("PRAGMA journal_mode=WAL")
    setup.execute("CREATE TABLE t (x)")
    setup.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(2000)])
    setup.commit()
    setup.close()
    monkeypatch.setattr(db, "engine", create_engine(f"sqlite:///{path}", connect_args={"timeout": 120}))
    monkeypatch.setattr(db, "is_sqlite", True)

    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM t").fetchone()  # a read snapshot held open, like a slow search
    writer = sqlite3.connect(path, timeout=5)
    writer.execute("INSERT INTO t VALUES (1)")
    writer.commit()  # the WAL now holds frames the reader's snapshot predates

    took = {}

    def run():
        start = time.monotonic()
        took["step"] = db.checkpoint()
        took["s"] = time.monotonic() - start

    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.2)
    start = time.monotonic()
    writer.execute("INSERT INTO t VALUES (2)")
    writer.commit()  # must not wait behind the checkpoint
    wrote = time.monotonic() - start
    t.join(10)
    reader.rollback()
    assert took["step"] == "passive"  # the reader was in the way: the reset waits for the next poll
    assert took["s"] < 3
    assert wrote < 3

    assert db.checkpoint() == "truncated"  # with no reader in the way the WAL is reset
    reader.close()
    writer.close()
