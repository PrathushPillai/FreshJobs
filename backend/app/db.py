import re

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

is_sqlite = settings.database_url.startswith("sqlite")
# The biggest integer SQLite (and Postgres bigint) stores: a bigger id or number in a request can't match
# anything, and binding it raised OverflowError (a 500), so request fields that reach a query are bounded by it.
INT64_MAX = 2**63 - 1
# 40 connections: three polling lanes, background refreshes and the API's worker threads all hold one at
# once. With the default 15, slow requests used them all up and the rest of the site waited for one.
engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False, "timeout": 120} if is_sqlite else {},
    **({"pool_size": 20, "max_overflow": 20, "pool_timeout": 60} if is_sqlite and ":memory:" not in settings.database_url and settings.database_url != "sqlite://" else {}),
)

if is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):
        # WAL lets the API keep reading while the poller writes.
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        # The database is ~9 GB and searches were slow mostly on their first, cold read (6-40 s, then
        # 0.4-2 s once cached). SQLite's default cache is 2 MB per connection: give each 32 MB, and read
        # through a memory map so pages already in Windows' file cache are used without copying.
        cur.execute("PRAGMA cache_size=-32768")  # 32 MB each; the memory map below is shared
        cur.execute("PRAGMA mmap_size=4294967296")
        cur.execute("PRAGMA temp_store=MEMORY")
        cur.close()


# SQLAlchemy renders no table hints on SQLite (with_hint() is silently dropped), so `indexed_by(stmt, index)` marks
# a SELECT with a comment and this hook writes "FROM jobs INDEXED BY <index>" into the SQL as it is sent. Registered
# on the Engine class so it also covers the tests' engine. Used where SQLite's own choice reads job rows: a search's
# capped count looked each full-text match up by rowid and read its row past the description (it_role is stored
# after it): "qa automation" in Texas 3.9 s and "tableau developer" in California 14 s on the server (2026-12-14),
# against ~0.1 s through ix_jobs_id_feed, which is kept warm.
_INDEX_HINT = re.compile(r"/\*INDEXED BY (\w+)\*/ ?(.*?\bFROM jobs)(?=\s)", re.S)


def indexed_by(stmt, index: str):
    return stmt.prefix_with(f"/*INDEXED BY {index}*/")


@event.listens_for(Engine, "before_cursor_execute", retval=True)
def _index_hints(conn, cursor, statement, parameters, context, executemany):
    if "/*INDEXED BY " in statement:
        if conn.dialect.name == "sqlite":
            statement = _INDEX_HINT.sub(lambda m: f"{m.group(2)} INDEXED BY {m.group(1)}", statement)
        else:
            statement = re.sub(r"/\*INDEXED BY \w+\*/ ?", "", statement)
    return statement, parameters


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


CHECKPOINT_WAIT_MS = 1000  # how long a WAL reset may wait for readers before giving up until the next poll
BUSY_TIMEOUT_MS = 120_000  # the engine's own timeout (connect_args), restored afterwards


def checkpoint() -> str:
    """Fold the WAL back into the database without ever stalling writers.

    A plain wal_checkpoint(TRUNCATE) waits, through the busy handler, for every reader to finish, and holds the
    writer lock while it waits: with the 120 s busy timeout, one long read (a cold search, a script) froze every
    save in every lane and the API for up to two minutes (2026-12-16: a job panel and seven score requests all
    finished at the same instant after 104 s; fast-lane polls spent 424 of 521 s in commits). So: a PASSIVE
    checkpoint (copies what it can, never waits), then TRUNCATE with a 1 s wait, which resets the file when no
    reader is in the way and otherwise leaves it for the next poll. Returns which step finished."""
    if not is_sqlite:
        return "not sqlite"
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)")
        conn.exec_driver_sql(f"PRAGMA busy_timeout={CHECKPOINT_WAIT_MS}")
        try:
            busy = conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").first()[0]
        finally:
            conn.exec_driver_sql(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
    return "passive" if busy else "truncated"


def init_db() -> None:
    from app import models  # noqa: F401  (register models)

    Base.metadata.create_all(engine)
    _add_missing_columns()
    _rebuild_applications()
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_jobs_feed"))  # superseded by ix_jobs_feed_v2
    if is_sqlite:
        _ensure_title_search()


def _rebuild_applications() -> None:
    """Before accounts, a job could be tracked once (UNIQUE job_id). Per user it's once per user, so the table is
    rebuilt once with the new constraint, keeping every row. SQLite can't drop a constraint in place."""
    if not is_sqlite:
        return
    with engine.begin() as conn:
        uniques = [r[1] for r in conn.exec_driver_sql("PRAGMA index_list(applications)") if r[2]]
        old = [i for i in uniques if [c[2] for c in conn.exec_driver_sql(f'PRAGMA index_info("{i}")')] == ["job_id"]]
        if not old:
            return
        cols = [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(applications)")]
        conn.exec_driver_sql("ALTER TABLE applications RENAME TO applications_old")
        for (name,) in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='applications_old' "
                                            "AND name NOT LIKE 'sqlite_autoindex%'").all():
            conn.exec_driver_sql(f'DROP INDEX "{name}"')
        Base.metadata.tables["applications"].create(conn)
        new_cols = {c.name for c in Base.metadata.tables["applications"].columns}
        keep = ", ".join(f'"{c}"' for c in cols if c in new_cols)
        conn.exec_driver_sql(f"INSERT INTO applications ({keep}) SELECT {keep} FROM applications_old")
        conn.exec_driver_sql("DROP TABLE applications_old")


def _add_missing_columns() -> None:
    """Tiny auto-migration: add model columns that an existing database doesn't have yet.

    Only handles added columns (new columns must be nullable or have a scalar default).
    Renames, type changes and drops need a real migration tool.
    """
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            existing = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing:
                    continue
                ddl = f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {col.type.compile(engine.dialect)}'
                default = col.default.arg if col.default is not None and col.default.is_scalar else None
                if default is not None:
                    ddl += f" DEFAULT {int(default) if isinstance(default, bool) else repr(default)}"
                conn.execute(text(ddl))
            have = {i["name"]: i["column_names"] for i in insp.get_indexes(table.name)}
            for index in table.indexes:
                wanted = [c.name for c in index.columns]
                if index.name in have and have[index.name] != wanted:
                    # Same name, new columns (2026-11-19: it_role appended to the feed's sort indexes, so hiding
                    # non-IT jobs stays index-only): rebuilt here, which takes minutes on a big jobs table.
                    conn.execute(text(f'DROP INDEX "{index.name}"'))
                    have.pop(index.name)
                if index.name not in have:
                    index.create(conn, checkfirst=True)
        for name in _OBSOLETE_INDEXES:  # replaced by a _v2; each copy costs write time on every insert
            conn.execute(text(f"DROP INDEX IF EXISTS {name}"))


# Indexes replaced by new versions in models.py: dropped at startup once the new one exists.
_OBSOLETE_INDEXES = ["ix_jobs_by_found", "ix_jobs_by_listed",
                     "ix_jobs_feed_v2",  # unused by any Feed plan, 804 MB of write time (2026-12-11)
                     # Covered by longer indexes with the same first column(s), so no plan picks them; ~600 MB of
                     # write time on every save (2026-12-14): company_id (ix_jobs_company_sync/_described),
                     # job_locations job_id (ix_job_locations_job_place) and country/state/city (ix_job_locations_
                     # place_job: a state lookup 0.04 s, a city 0.7 s, the planner's own choice either way);
                     # posted_at, listed_at and h1b_filings (feed plans walk ix_jobs_by_listed_v2/_by_sponsor).
                     "ix_jobs_company_id", "ix_jobs_posted_at", "ix_jobs_listed_at", "ix_jobs_h1b_filings",
                     "ix_job_locations_job_id", "ix_job_locations_city", "ix_job_locations_state",
                     "ix_job_locations_country"]


# Full-text index over job titles and employer names, kept in sync with `jobs` by triggers.
# Title search MATCHes it instead of LIKE-scanning every row (ms instead of seconds; see main._title_search).
_FTS_DDL = [
    "CREATE VIRTUAL TABLE jobs_fts USING fts5(title, company_name, content='jobs', content_rowid='id')",
    """CREATE TRIGGER jobs_fts_ai AFTER INSERT ON jobs BEGIN
         INSERT INTO jobs_fts(rowid, title, company_name) VALUES (new.id, new.title, new.company_name); END""",
    """CREATE TRIGGER jobs_fts_ad AFTER DELETE ON jobs BEGIN
         INSERT INTO jobs_fts(jobs_fts, rowid, title, company_name) VALUES ('delete', old.id, old.title, old.company_name); END""",
    """CREATE TRIGGER jobs_fts_au AFTER UPDATE OF title, company_name ON jobs BEGIN
         INSERT INTO jobs_fts(jobs_fts, rowid, title, company_name) VALUES ('delete', old.id, old.title, old.company_name);
         INSERT INTO jobs_fts(rowid, title, company_name) VALUES (new.id, new.title, new.company_name); END""",
]


def _ensure_title_search() -> None:
    with engine.begin() as conn:
        # The triggers go when `jobs` is dropped (tests do), leaving a stale index: then start over.
        if conn.execute(text("SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = 'jobs_fts_ai'")).first():
            return
        conn.execute(text("DROP TABLE IF EXISTS jobs_fts"))
        for ddl in _FTS_DDL:
            conn.execute(text(ddl))
        conn.execute(text("INSERT INTO jobs_fts(jobs_fts) VALUES ('rebuild')"))  # index existing jobs


def get_session():
    with SessionLocal() as session:
        yield session


# The indexes a Feed page or search reads (2026-12-10). The server's database (26 GB) is bigger than its memory
# (16 GB), and its disk reads ~10 MB/s, so a search whose pages were never read took 1-16 s the first time and
# 0.2-0.5 s after. Together these are ~2.5 GB, which fit in the ~6 GB the server leaves free: reading them once
# at startup (about 5 minutes) and touching them every WARM_EVERY_SECONDS keeps them in the OS file cache.
WARM_INDEXES = ["jobs_fts_data", "jobs_fts_idx", "ix_jobs_id_feed", "ix_jobs_by_listed_v2", "ix_jobs_by_found_v2",
                "ix_job_locations_place_job", "ix_job_locations_job_place", "ix_jobs_by_company", "ix_jobs_by_sponsor",
                # Small ones the Feed's default filters and sorts read (consultancies hidden, pay, Best match, unseen):
                # the For you page was cold for 4-12 s after quiet stretches while ix_jobs_staffing wasn't here.
                "ix_jobs_staffing", "ix_jobs_by_pay", "ix_jobs_pay_year", "ix_user_job_matches_score", "unseen_jobs",
                # The jobs table itself: 1.7 GB once descriptions moved out (2026-12-18), so a page that reads rows
                # (a job's card, filters on columns no index covers) finds them in memory too.
                "jobs"]
WARM_EVERY_SECONDS = 1800


def warm_indexes(names: list[str] | None = None) -> dict[str, float]:
    """Read every page of the Feed's indexes once (dbstat walks a b-tree page by page), so they're in the OS
    file cache. Read-only, its own connection; seconds once warm. Returns seconds per index."""
    import sqlite3
    import time

    path = engine.url.database
    if not is_sqlite or not path or path == ":memory:":
        return {}
    out = {}
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=60)
    try:
        for name in names or WARM_INDEXES:
            t = time.monotonic()
            row = db.execute("SELECT type, tbl_name FROM sqlite_master WHERE name = ?", (name,)).fetchone()
            if row is None:
                continue
            try:
                db.execute("SELECT pgsize FROM dbstat WHERE name = ? AND aggregate = 1", (name,)).fetchone()
            except sqlite3.Error:  # a build without dbstat (Windows' Python): walk it with a query instead
                kind, table = row
                walk = (f'SELECT count(*) FROM "{table}" INDEXED BY "{name}"' if kind == "index"
                        else f'SELECT count(*) FROM "{name}"')
                if name.endswith("_data"):  # an FTS5 data table: the blocks hold the index itself
                    walk = f'SELECT sum(length(block)) FROM "{name}"'
                db.execute(walk).fetchone()
            out[name] = round(time.monotonic() - t, 1)
    finally:
        db.close()
    return out


def keep_indexes_warm() -> None:
    """Background thread: warm_indexes at startup, then every WARM_EVERY_SECONDS."""
    import logging
    import time

    log = logging.getLogger(__name__)
    while True:
        try:
            took = warm_indexes()
            log.info("Feed indexes warmed in %.0f s", sum(took.values()))
        except Exception as e:  # never let this thread die
            log.warning("Warming the Feed indexes failed: %s", e)
        time.sleep(WARM_EVERY_SECONDS)
