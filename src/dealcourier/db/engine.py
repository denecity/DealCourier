"""Database engine and session management."""

import logging
from pathlib import Path

from sqlalchemy import create_engine, event, inspect, select, text, update
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.pool import NullPool

from dealcourier.db import hunts  # also registers the hunt-table create/drop events
from dealcourier.db.models import Base, SearchItem

logger = logging.getLogger("dealcourier.db.engine")

_engine = None
_SessionLocal = None


def init_db(database_path: str) -> None:
    """Initialize the database engine and create all tables.

    Uses NullPool for SQLite — connections are created/closed on demand.
    This avoids QueuePool exhaustion when many sessions are opened
    concurrently (e.g. during batch evaluation).
    """
    global _engine, _SessionLocal

    db_path = Path(database_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    _engine = create_engine(
        f"sqlite:///{db_path}",
        echo=False,
        poolclass=NullPool,
    )

    @event.listens_for(_engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):
        """WAL + a busy timeout, required for the parallel evaluation workers.

        The default rollback journal blocks readers during any write, so
        several evaluation threads plus the scraper plus the web UI would
        collide on 'database is locked'. WAL lets readers run during writes,
        and busy_timeout makes a writer wait its turn instead of failing
        immediately.
        """
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=15000")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()

    _SessionLocal = sessionmaker(bind=_engine)

    _refuse_unmigrated(_engine)
    Base.metadata.create_all(_engine)
    _run_migrations(_engine)
    with _engine.begin() as conn:
        for (hunt_id,) in conn.execute(select(SearchItem.id)):
            hunts.create(conn, hunt_id)
            _retire_columns(conn, hunt_id)
    _locate_v1_listings(_engine)

    from dealcourier import users
    from dealcourier.pipeline import metrics

    session = _SessionLocal()
    try:
        users.sync(session)
        # Metrics: a hunt's markers, ratings and thresholds become its metrics
        # (docs/metrics-spec.md); idempotent, what they were is kept.
        migrated = metrics.migrate(session)
        if migrated:
            logger.info(f"Migration: {migrated} hunt(s) moved to metrics")
        from dealcourier.db import versions

        started = versions.baseline_all(session)
        if started:
            logger.info(f"Versions: {started} hunt(s) got a first configuration version")
    finally:
        session.close()


def _refuse_unmigrated(engine) -> None:
    """The one-off migrations from v1.2 to v3 (shared listings, hunt tables,
    rollups, stored configurations) shipped up to v3 stage 10 and are gone.
    A database they never ran on would lose its v1 listings here."""
    insp = inspect(engine)
    tables = insp.get_table_names()
    hunt_tables = [t for t in tables if t.startswith("hunt_")]
    with engine.connect() as conn:
        unconfigured = "search_items" in tables and (
            "config" not in {c["name"] for c in insp.get_columns("search_items")} or conn.scalar(text(
                "SELECT count(*) FROM search_items WHERE json_extract(config, '$.generators') IS NULL")))
        uncopied = "listings_v1" in tables and not conn.scalar(text("SELECT count(*) FROM listings"))
    if (uncopied or "scrape_runs" in tables or unconfigured
            or any("stage" not in {c["name"] for c in insp.get_columns(t)} for t in hunt_tables)):
        raise RuntimeError("This database predates v3. v3.0 uses a new schema and cannot open a v1.2 "
                           "database directly -- back up and move data/dealcourier.db aside to start fresh.")


def _retire_columns(conn, hunt_id: int) -> None:
    """v3 stage 11: v1's single score becomes the overall rating it was, and
    the columns only the v1 screens read are hidden (never dropped, §3)."""
    existing = {c["name"] for c in inspect(conn).get_columns(hunts.name(hunt_id))}
    retired = [c for c in hunts.RETIRED if c in existing]
    if not retired:
        return
    hunt = conn.execute(select(SearchItem.config).where(SearchItem.id == hunt_id)).scalar()
    hidden = set((hunt or {}).get("hidden_columns") or [])
    if hidden >= set(retired):
        return
    if "score" in existing:
        hunts.add_column(conn, hunt_id, "rating_overall", "float")
        conn.execute(text(f"UPDATE {hunts.name(hunt_id)} SET rating_overall = score "
                          "WHERE rating_overall IS NULL"))
    config = {**(hunt or {}), "hidden_columns": sorted(hidden | set(retired))}
    conn.execute(update(SearchItem.__table__).where(SearchItem.id == hunt_id).values(config=config))


def _locate_v1_listings(engine) -> None:
    """v3 stage 11: v1 kept marketplace listings' postcodes but not their
    coordinates (it measured distances on the fly), so judging one again found
    no distance. They get their postcode's centroid, as intake gives new ones.
    Only Swiss ones (all v1 listings were): the table is bundled, no network."""
    from dealcourier import geo

    with engine.connect() as conn:
        rows = conn.execute(text("SELECT id, postcode FROM listings WHERE lat IS NULL "
                                 "AND postcode IS NOT NULL AND country = 'CH'")).all()
    found = [{"i": i, "lat": p[0], "lon": p[1]} for i, code in rows if (p := geo.postcode(code, "CH"))]
    if found:
        with engine.begin() as conn:
            conn.execute(text("UPDATE listings SET lat = :lat, lon = :lon, geo_precision = 'postcode' "
                              "WHERE id = :i"), found)
        logger.info(f"Migration: located {len(found)} v1 listings by their postcode")


def _run_migrations(engine) -> None:
    """Add the columns the code gained, drop what it no longer has."""
    insp = inspect(engine)

    # v3 stage 11: v1's listings (copied into shared listings and hunt tables
    # in stage 3; _refuse_unmigrated checks that) and product knowledge
    # (retired in stage 7), after a final backup
    # (data/backups/dealcourier-pre-stage11-*.db).
    dropped_tables = ["log_entries", "listings_v1", "products"]

    # Obsolete columns must actually be dropped, not just ignored by the ORM:
    # one that is NOT NULL without a default would fail every new INSERT.
    # Requires SQLite 3.35+. A hunt's Discord webhook went with Discord: alerts
    # are web push to the owner's devices now.
    dropped_columns = [("prompts", "model"), ("search_items", "kind"),
                       ("search_items", "discord_webhook_url")]
    added_columns = [("action_log", "listings", "JSON"), ("judgements", "config_version", "INTEGER")]

    with engine.connect() as conn:
        for table, column, kind in added_columns:
            if table in insp.get_table_names() and column not in [c["name"] for c in insp.get_columns(table)]:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {kind}"))
                conn.commit()
                logger.info(f"Migration: added column {table}.{column}")

        for table in dropped_tables:
            if table in insp.get_table_names():
                conn.execute(text(f"DROP TABLE {table}"))
                conn.commit()
                logger.info(f"Migration: dropped obsolete table {table}")

        for table, column in dropped_columns:
            if table not in insp.get_table_names():
                continue
            if column not in [c["name"] for c in insp.get_columns(table)]:
                continue
            try:
                conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
                conn.commit()
                logger.info(f"Migration: dropped obsolete column {table}.{column}")
            except Exception as e:
                conn.rollback()
                logger.warning(
                    f"Could not drop {table}.{column} ({e}). Harmless unless a new "
                    f"{table} row is inserted; upgrade SQLite to 3.35+ to clear it."
                )


def get_session() -> Session:
    """Get a new database session."""
    if _SessionLocal is None:
        raise RuntimeError("Database not initialized. Call init_db() first.")
    return _SessionLocal()


def get_engine():
    """Get the database engine."""
    if _engine is None:
        raise RuntimeError("Database not initialized. Call init_db() first.")
    return _engine
