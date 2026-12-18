"""Move job descriptions out of the jobs table into job_texts (2026-12-17), once per database.

In the jobs row a description (~5 KB) put every later column (it_role, employer_kind, pay, last_seen_at...) past
overflow pages, so reading any of them meant reading the description: the root of most slow queries. After the move
the jobs table is a few GB instead of ~9 and stays in memory.

Run with the backend and every other writer stopped (it switches the journal off for speed: restore the backup if it
is interrupted):
    PYTHONPATH=. .venv/bin/python scripts/move_descriptions.py --db PATH [--vacuum-into NEW_PATH]
Steps: copy each non-empty description into job_texts, drop jobs.description, check the counts, and (with
--vacuum-into) write a compacted copy to NEW_PATH and quick_check it; swapping the files is the caller's job.
"""
import argparse
import sqlite3
import time

DDL = ("CREATE TABLE IF NOT EXISTS job_texts (job_id INTEGER NOT NULL, description TEXT NOT NULL, "
       "PRIMARY KEY (job_id), FOREIGN KEY(job_id) REFERENCES jobs (id) ON DELETE CASCADE)")


def columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]


def move(path: str, vacuum_into: str | None = None, check: bool = True) -> dict:
    started = time.time()
    con = sqlite3.connect(path, isolation_level=None, timeout=60)
    out: dict = {}

    def step(name: str) -> None:
        out[name] = round(time.time() - started)
        print(f"{name}: {out[name]} s", flush=True)

    if "description" not in columns(con, "jobs"):
        print("already moved: jobs has no description column")
        out["already"] = True
    else:
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute("PRAGMA cache_size=-1000000")  # 1 GB
        con.execute("PRAGMA temp_store=FILE")
        want = con.execute("SELECT count(*) FROM jobs WHERE description IS NOT NULL AND description != ''").fetchone()[0]
        step(f"counted {want:,} descriptions")
        con.execute(DDL)
        con.execute("BEGIN")
        con.execute("INSERT OR REPLACE INTO job_texts (job_id, description) SELECT id, description FROM jobs "
                    "WHERE description IS NOT NULL AND description != '' ORDER BY id")
        con.execute("COMMIT")
        have = con.execute("SELECT count(*) FROM job_texts").fetchone()[0]
        if have != want:
            raise SystemExit(f"copied {have:,} of {want:,} descriptions: stopping before the column is dropped")
        step(f"copied {have:,} descriptions")
        con.execute("ALTER TABLE jobs DROP COLUMN description")
        step("dropped jobs.description")
        out["descriptions"] = have
        con.execute("PRAGMA journal_mode=WAL")
    if vacuum_into:
        con.execute("VACUUM INTO ?", (vacuum_into,))
        step(f"compacted into {vacuum_into}")
        if check:
            new = sqlite3.connect(vacuum_into, isolation_level=None)
            result = new.execute("PRAGMA quick_check").fetchone()[0]
            new.execute("PRAGMA journal_mode=WAL")
            new.close()
            if result != "ok":
                raise SystemExit(f"quick_check of {vacuum_into}: {result}")
            step("quick_check ok")
    con.close()
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--vacuum-into")
    ap.add_argument("--no-check", action="store_true", help="skip quick_check of the compacted copy")
    args = ap.parse_args()
    print(move(args.db, args.vacuum_into, not args.no_check))
