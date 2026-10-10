"""Mounting the MCP endpoint into the dashboard app.

The secret path is the only thing standing between the public internet and a
tool that rewrites hunts, so the cases worth pinning are the ones where it is
absent, weak, or wrong.
"""

import pytest
from fastapi import FastAPI

from dealcourier.config import SECRET_KEYS, get_config, set_config_value
from dealcourier.web import mcp_mount


@pytest.fixture(autouse=True)
def _unmounted():
    """Reset the module flag: mounting is a one-shot process-wide side effect."""
    mcp_mount._mounted = False
    yield
    mcp_mount._mounted = False


def test_not_mounted_without_a_secret(db):
    """The default. An endpoint that can rewrite hunts must not appear just
    because someone pointed a tunnel at the dashboard."""
    assert not get_config().mcp_secret

    app = FastAPI()
    assert mcp_mount.mount(app) is None
    assert not any(getattr(r, "path", "") == "/mcp" for r in app.routes)


def test_mounted_when_a_secret_is_configured(db):
    set_config_value("mcp_secret", mcp_mount.new_secret())

    app = FastAPI()
    path = mcp_mount.mount(app)

    assert path == f"/mcp/{get_config().mcp_secret}"
    assert any(getattr(r, "path", "") == "/mcp" for r in app.routes)


def test_a_weak_secret_is_refused(db):
    """A hand-typed 'secret' is not one, and a slash would not even route."""
    for bad in ("hunts", "letmein", "a/b/c-plus-plenty-of-length-here"):
        set_config_value("mcp_secret", bad)
        app = FastAPI()
        assert mcp_mount.mount(app) is None, bad


def test_the_secret_is_treated_as_a_credential():
    """It is a bearer credential in URL form, so it must never be logged or
    returned by the settings API."""
    assert "mcp_secret" in SECRET_KEYS


def test_new_secret_is_long_and_unique():
    a, b = mcp_mount.new_secret(), mcp_mount.new_secret()
    assert a != b
    assert len(a) >= 32


def test_allowed_hosts_include_the_public_name_and_localhost(db):
    """cloudflared forwards the public hostname, and the SDK rejects a Host it
    was not told about -- so leaving it out 421s every tunnelled request."""
    set_config_value("mcp_allowed_hosts", "dealcourier.example.org")

    hosts = mcp_mount._allowed_hosts(get_config())

    assert "dealcourier.example.org" in hosts
    assert "localhost" in hosts
    assert f"127.0.0.1:{get_config().port}" in hosts


def test_allowed_hosts_accepts_several_names(db):
    set_config_value("mcp_allowed_hosts", "a.example.org, b.example.org")
    hosts = mcp_mount._allowed_hosts(get_config())
    assert "a.example.org" in hosts
    assert "b.example.org" in hosts
