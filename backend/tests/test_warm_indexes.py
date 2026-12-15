"""Warming the Feed's indexes into the OS file cache (2026-12-10)."""

import sqlite3

from app import db


def test_warm_indexes_reads_each_index_of_a_file_database(tmp_path, monkeypatch):
    path = tmp_path / "w.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (a INTEGER, b TEXT)")
    con.execute("CREATE INDEX ix_t_a ON t (a)")
    con.executemany("INSERT INTO t VALUES (?, ?)", [(i, "x" * 50) for i in range(2000)])
    con.commit()
    con.close()

    class Url:
        database = str(path)

    class Engine:
        url = Url()

    monkeypatch.setattr(db, "engine", Engine())
    monkeypatch.setattr(db, "is_sqlite", True)
    took = db.warm_indexes(["ix_t_a", "no_such_index"])
    assert list(took) == ["ix_t_a"]  # a missing index is skipped, not an error


def test_warm_indexes_does_nothing_for_an_in_memory_database():
    assert db.warm_indexes() == {}
