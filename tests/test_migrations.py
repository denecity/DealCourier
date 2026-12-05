"""Schema migrations against a database created by the *previous* release."""

import sqlite3

import pytest
from sqlalchemy import select

from dealcourier.db.engine import get_session, init_db
from dealcourier.db.models import Prompt, SearchItem
from dealcourier.timeutil import utc_now


def make_v1_db(path):
    """A v1.2 database: listings carry their hunt and verdicts inline."""
    c = sqlite3.connect(path)
    c.executescript(
        """
        CREATE TABLE listings (
            id INTEGER PRIMARY KEY, platform VARCHAR NOT NULL,
            platform_id VARCHAR NOT NULL, title VARCHAR NOT NULL,
            price INTEGER NOT NULL, url VARCHAR NOT NULL, search_item_id INTEGER
        );
        CREATE TABLE search_items (
            id INTEGER PRIMARY KEY, name VARCHAR NOT NULL, enabled BOOLEAN,
            platforms JSON, created_at DATETIME, updated_at DATETIME
        );
        INSERT INTO search_items (id, name) VALUES (1, 'lamps');
        INSERT INTO listings VALUES (1, 'tutti', 'abc', 'old listing', 100, 'https://x.test/1', 1);
        """
    )
    c.commit()
    c.close()


@pytest.fixture()
def stage10(tmp_path):
    """A database as v3 stage 10 left it: what stage 11 retires still there."""
    path = str(tmp_path / "stage10.db")
    init_db(path)
    session = get_session()
    session.add(SearchItem(name="lamps"))
    session.commit()
    session.close()
    c = sqlite3.connect(path)
    c.executescript(
        """
        CREATE TABLE listings_v1 (id INTEGER PRIMARY KEY, platform VARCHAR, title VARCHAR);
        INSERT INTO listings_v1 VALUES (1, 'tutti', 'old listing');
        CREATE TABLE products (id INTEGER PRIMARY KEY, name VARCHAR);
        CREATE TABLE log_entries (id INTEGER PRIMARY KEY, message TEXT);
        ALTER TABLE search_items ADD COLUMN kind VARCHAR DEFAULT 'goods';
        ALTER TABLE prompts ADD COLUMN model VARCHAR NOT NULL DEFAULT '';
        INSERT INTO listings (id, source, source_id, url, first_seen, last_seen, status, title,
                              text, currency, price_period, images, attributes, postcode, country)
            VALUES (1, 'tutti', 'abc', 'u', '2026-10-01', '2026-10-01', 'active', 'old listing',
                    '', 'CHF', 'once', '[]', '{}', '8001', 'CH');
        ALTER TABLE hunt_1 ADD COLUMN score FLOAT;
        ALTER TABLE hunt_1 ADD COLUMN components JSON;
        INSERT INTO hunt_1 (listing_id, state, score, rank) VALUES (1, 'passed', 81, 81);
        INSERT INTO prompts (name, system_prompt, user_prompt_template, response_schema,
                             updated_at, customized, model)
            VALUES ('legacy', 's', 'u', '{}', '2026-01-01 00:00:00', 0, 'x');
        """
    )
    c.commit()
    c.close()
    init_db(path)
    return path


def tables(db_path):
    c = sqlite3.connect(db_path)
    try:
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        c.close()


def columns(db_path, table):
    c = sqlite3.connect(db_path)
    try:
        return [r[1] for r in c.execute(f"PRAGMA table_info({table})")]
    finally:
        c.close()


def test_a_v1_database_is_refused_and_left_alone(tmp_path):
    """Its migration shipped up to stage 10; dropping `listings_v1` on a
    database it never ran on would lose every listing."""
    path = str(tmp_path / "v1.db")
    make_v1_db(path)
    with pytest.raises(RuntimeError, match="predates v3"):
        init_db(path)
    assert tables(path) == {"listings", "search_items"}


def test_stage11_drops_what_v1_left(stage10):
    assert not {"listings_v1", "products", "log_entries"} & tables(stage10)
    assert "kind" not in columns(stage10, "search_items")
    assert "model" not in columns(stage10, "prompts")


def test_stage11_keeps_v1_scores_as_the_overall_rating(stage10):
    """Columns are hidden, never dropped, while their hunt lives (§3)."""
    c = sqlite3.connect(stage10)
    try:
        assert c.execute("SELECT score, rating_overall FROM hunt_1").fetchall() == [(81, 81)]
    finally:
        c.close()
    session = get_session()
    try:
        assert session.get(SearchItem, 1).config["hidden_columns"] == ["components", "score"]
    finally:
        session.close()


def test_stage11_locates_v1_listings_by_their_postcode(stage10):
    """v1 measured distances on the fly and never stored coordinates."""
    c = sqlite3.connect(stage10)
    try:
        lat, lon, precision = c.execute("SELECT lat, lon, geo_precision FROM listings").fetchone()
    finally:
        c.close()
    assert abs(lat - 47.37) < 0.05 and abs(lon - 8.54) < 0.05 and precision == "postcode"


def test_can_insert_a_new_prompt_after_migration(stage10):
    """prompts.model was NOT NULL with no default: left in place, every new
    prompt insert would fail."""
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


def test_wal_enabled(stage10):
    """Parallel evaluation workers need WAL to avoid lock contention."""
    c = sqlite3.connect(stage10)
    try:
        assert c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        c.close()
