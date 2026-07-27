"""Database engine and session management."""

import logging
from pathlib import Path
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.pool import NullPool

from dealcourier.db.models import Base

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

    Base.metadata.create_all(_engine)
    _run_migrations(_engine)


def _run_migrations(engine) -> None:
    """Add any missing columns to existing tables."""
    insp = inspect(engine)

    # Map of (table_name, column_name) -> SQL to add it
    migrations = [
        ("search_items", "eval_hint", "ALTER TABLE search_items ADD COLUMN eval_hint TEXT"),
        ("search_items", "knowledge_base", "ALTER TABLE search_items ADD COLUMN knowledge_base TEXT"),
        ("listings", "auction_end_at", "ALTER TABLE listings ADD COLUMN auction_end_at DATETIME"),
        ("prompts", "customized", "ALTER TABLE prompts ADD COLUMN customized BOOLEAN DEFAULT 0"),
        # Existing rows predate hybrid tracking. Defaulting to 1 (buyable) is
        # right for tutti/anibis and for ricardo buy-now; the only rows it
        # mislabels are historic pure auctions, which have all long since ended.
        ("listings", "has_buy_now", "ALTER TABLE listings ADD COLUMN has_buy_now BOOLEAN DEFAULT 1"),
        ("search_items", "include_auctions", "ALTER TABLE search_items ADD COLUMN include_auctions BOOLEAN DEFAULT 1"),
        ("search_items", "include_free", "ALTER TABLE search_items ADD COLUMN include_free BOOLEAN DEFAULT 0"),
        # NULL, not a default: existing rows genuinely have no relevance verdict
        # and must not be mistaken for "judged irrelevant".
        ("listings", "is_relevant", "ALTER TABLE listings ADD COLUMN is_relevant BOOLEAN"),
        ("listings", "relevance_reason", "ALTER TABLE listings ADD COLUMN relevance_reason TEXT"),
        # NULL means "use the global webhook", so no default here either.
        ("search_items", "discord_webhook_url",
         "ALTER TABLE search_items ADD COLUMN discord_webhook_url VARCHAR"),
    ]

    dropped_tables = ["log_entries"]

    # Obsolete columns must actually be dropped, not just ignored by the ORM.
    # prompts.model was NOT NULL with no SQL default, so once the ORM stopped
    # populating it, any INSERT of a new prompt would fail with an
    # IntegrityError on existing databases. Requires SQLite 3.35+.
    dropped_columns = [("prompts", "model")]

    with engine.connect() as conn:
        for table, column, sql in migrations:
            if table in insp.get_table_names():
                existing = [c["name"] for c in insp.get_columns(table)]
                if column not in existing:
                    conn.execute(text(sql))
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
