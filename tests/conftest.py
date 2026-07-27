"""Shared fixtures. Every test runs against a throwaway SQLite file."""

import os
import tempfile

import pytest

from dealcourier.config import load_config
from dealcourier.db.engine import get_session, init_db
from dealcourier.db.models import SearchItem
from dealcourier.timeutil import utc_now


@pytest.fixture(autouse=True)
def _never_touch_real_files(tmp_path, monkeypatch):
    """Guard: no test may read or write the real config.yaml or database.

    This is autouse and unconditional because the alternative already went
    wrong once -- config-writer tests that didn't request the `db` fixture
    resolved the default relative path and overwrote the developer's real
    config.yaml. Pointing DEALCOURIER_CONFIG at a temp file and chdir'ing out
    of the project directory closes both routes.
    """
    monkeypatch.setenv("DEALCOURIER_CONFIG", str(tmp_path / "isolated-config.yaml"))
    monkeypatch.chdir(tmp_path)
    # Reset the module globals so one test's config can't leak into the next.
    import dealcourier.config as config_module
    monkeypatch.setattr(config_module, "_config", None, raising=False)
    monkeypatch.setattr(config_module, "_config_path", None, raising=False)
    yield


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """A fresh initialised database, isolated per test."""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text('api_key: "test"\nlog_level: "DEBUG"\n', encoding="utf-8")
    monkeypatch.setenv("DEALCOURIER_CONFIG", str(cfg_path))
    load_config(str(cfg_path))
    init_db(str(tmp_path / "test.db"))
    yield


@pytest.fixture()
def search_item(db):
    """An enabled search item with default filters."""
    session = get_session()
    try:
        item = SearchItem(
            name="Test Hunt",
            enabled=True,
            platforms=["tutti", "ricardo"],
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        session.add(item)
        session.commit()
        return item.id
    finally:
        session.close()
