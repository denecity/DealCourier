"""Schema migrations against a database created by the *previous* release."""

import sqlite3

import pytest
from sqlalchemy import select

from dealcourier.db.engine import get_session, init_db
from dealcourier.db.models import Prompt
from dealcourier.timeutil import utc_now


def make_legacy_db(path):
    """Recreate the pre-upgrade schema: no new columns, obsolete ones present."""
    c = sqlite3.connect(path)
    c.executescript(
        """
        CREATE TABLE listings (
            id INTEGER PRIMARY KEY, platform VARCHAR NOT NULL,
            platform_id VARCHAR NOT NULL, title VARCHAR NOT NULL,
            price INTEGER NOT NULL, url VARCHAR NOT NULL,
            currency VARCHAR, evaluated BOOLEAN, notified BOOLEAN,
            shipping_cost FLOAT, scraped_at DATETIME
        );
        CREATE TABLE search_items (
            id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, enabled BOOLEAN,
            platforms JSON, search_terms_specific_count INTEGER,
            search_terms_general_count INTEGER, created_at DATETIME,
            updated_at DATETIME
        );
        CREATE TABLE prompts (
            id INTEGER PRIMARY KEY, name VARCHAR NOT NULL UNIQUE,
            system_prompt TEXT NOT NULL, user_prompt_template TEXT NOT NULL,
            response_schema JSON NOT NULL,
            model VARCHAR NOT NULL,          -- obsolete, NOT NULL, no default
            description TEXT, updated_at DATETIME NOT NULL
        );
        CREATE TABLE log_entries (          -- obsolete table
            id INTEGER PRIMARY KEY, timestamp DATETIME, level VARCHAR,
            logger_name VARCHAR, message TEXT
        );
        INSERT INTO listings (id, platform, platform_id, title, price, url)
            VALUES (1, 'tutti', 'abc', 'old listing', 100, 'https://x.test/1');
        INSERT INTO prompts (name, system_prompt, user_prompt_template,
                             response_schema, model, updated_at)
            VALUES ('legacy', 's', 'u', '{}', '', '2026-01-01 00:00:00');
        """
    )
    c.commit()
    c.close()


@pytest.fixture()
def migrated(tmp_path):
    db_path = tmp_path / "legacy.db"
    make_legacy_db(str(db_path))
    init_db(str(db_path))
    return str(db_path)


def columns(db_path, table):
    c = sqlite3.connect(db_path)
    try:
        return [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    finally:
        c.close()


def test_new_columns_added(migrated):
    assert "has_buy_now" in columns(migrated, "listings")
    assert "include_auctions" in columns(migrated, "search_items")
    assert "include_free" in columns(migrated, "search_items")


def test_existing_rows_preserved(migrated):
    c = sqlite3.connect(migrated)
    try:
        assert c.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 1
        # Pre-existing listings default to buyable, which is right for
        # classifieds and ricardo buy-now.
        assert c.execute("SELECT has_buy_now FROM listings WHERE id=1").fetchone()[0] == 1
    finally:
        c.close()


def test_obsolete_table_dropped(migrated):
    c = sqlite3.connect(migrated)
    try:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        c.close()
    assert "log_entries" not in tables


def test_obsolete_notnull_column_dropped(migrated):
    """prompts.model was NOT NULL with no default; leaving it made every new
    prompt insert fail with an IntegrityError on upgraded databases."""
    assert "model" not in columns(migrated, "prompts")


def test_can_insert_a_new_prompt_after_migration(migrated):
    """The regression the dropped column exists to prevent."""
    session = get_session()
    try:
        session.add(Prompt(
            name="brand_new", system_prompt="s", user_prompt_template="u",
            response_schema={}, updated_at=utc_now(),
        ))
        session.commit()
        names = set(session.execute(select(Prompt.name)).scalars().all())
    finally:
        session.close()
    assert {"legacy", "brand_new"} <= names


def test_wal_enabled(migrated):
    """Parallel evaluation workers need WAL to avoid lock contention."""
    c = sqlite3.connect(migrated)
    try:
        assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        c.close()
