"""Guards for the parts of the frontend that fail silently.

Nothing here renders a page. These check failure modes that produce a
broken-looking dashboard without a single error in the log:

* a stale cached stylesheet applied to new markup, which looks exactly like
  broken CSS: new controls unstyled while old ones are fine;
* markup built as strings naming a handler that no longer exists;
* settings that repaint while typed into, or save another hunt's value.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[1] / "src/dealcourier/web/frontend"
INDEX = FRONTEND / "templates/index.html"


# ─── Cache busting ────────────────────────────────────────────────────────

def test_every_stylesheet_and_script_is_versioned():
    """A cached app.css served against new markup renders the new controls
    unstyled and everything else fine — indistinguishable from a CSS bug, and
    it wasted a round trip diagnosing exactly that."""
    html = INDEX.read_text(encoding="utf-8")
    assets = re.findall(r'(?:href|src)="(/static/[^"]+\.(?:css|js)[^"]*)"', html)
    assert assets, "no static assets found in index.html"

    unversioned = [a for a in assets if "?v=" not in a]
    assert not unversioned, f"missing cache-busting version: {unversioned}"


def test_the_version_placeholder_is_substituted_at_request_time():
    from dealcourier.web.app import static_version

    version = static_version()
    assert version.isdigit() and int(version) > 0


def test_the_version_changes_when_a_file_changes(tmp_path, monkeypatch):
    """Otherwise it is decoration: the browser keeps the old copy forever."""
    import dealcourier.web.app as web_app

    static = tmp_path / "static"
    (static / "css").mkdir(parents=True)
    asset = static / "css" / "app.css"
    asset.write_text("a{}", encoding="utf-8")
    monkeypatch.setattr(web_app, "static_dir", static)

    first = web_app.static_version()
    import os
    os.utime(asset, (0, 1_700_000_000))
    assert web_app.static_version() != first


# ─── Scripts ──────────────────────────────────────────────────────────────

SCRIPTS = sorted((FRONTEND / "static/js").glob("*.js"))


def js(name: str) -> str:
    return (FRONTEND / "static/js" / name).read_text(encoding="utf-8")


def test_index_loads_every_script_and_the_shell_last():
    """Plain globals in load order: app.js boots, so it must come after every
    file whose functions it calls."""
    html = INDEX.read_text(encoding="utf-8")
    loaded = re.findall(r'src="/static/js/([\w.]+)\?v=', html)
    assert sorted(loaded) == [p.name for p in SCRIPTS]
    assert loaded[0] == "utils.js" and loaded[-1] == "app.js"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_every_script_parses(script):
    result = subprocess.run(["node", "--check", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_every_inline_handler_names_a_defined_function():
    """Markup is built as strings, so a renamed function leaves a button that
    silently does nothing: only clicking it throws."""
    source = "\n".join(p.read_text(encoding="utf-8") for p in SCRIPTS)
    defined = set(re.findall(r"^(?:async )?function (\w+)", source, re.M))
    called = set()
    for handler in re.findall(r"on(?:click|input|change|keydown)=\"([^\"]*)", source):
        called |= set(re.findall(r"(?<![.\w])([a-zA-Z_]\w*)(?=\(|\.bind\()", handler))
    assert len(called) > 30, "the handler scan found almost nothing: the pattern no longer matches"
    builtins = {"if", "event", "this", "Number", "setTimeout", "confirm"}
    assert not (called - defined - builtins), f"undefined handlers: {sorted(called - defined - builtins)}"


def test_typed_fields_never_repaint():
    """Repainting while typing rebuilds the input and loses the caret."""
    for name, source in (("huntsettings.js", js("huntsettings.js")), ("workspace.js", js("workspace.js"))):
        for fn in ("setField", "editRating", "editPlace", "setBound", "setQuery"):
            # One-liners end "}\n", longer bodies at a closing brace on its own line.
            match = re.search(r"^function " + fn + r"\(.*?(?:\}\n|\n\})", source, re.M | re.S)
            if match:
                assert "paint" not in match.group(0).replace("drawEditor", ""), f"{name}:{fn} repaints"


def test_a_debounced_hunt_save_captures_its_value_before_the_timer():
    """Hunt settings save live on a debounce. Reading the hunt inside the
    timer instead of before it meant that opening another hunt during the
    debounce sent THAT hunt's value to THIS hunt's id: it renamed one hunt to
    another's name in testing."""
    body = re.search(r"^function pushHunt\(.*?\n\}", js("huntsettings.js"), re.M | re.S)
    assert body, "pushHunt not found"
    before, _, after = body.group(0).partition("later(")
    assert "const id = ws.id" in before, "hunt id read late"
    assert "ws.hunt[key]" in before, "field value read late"
    assert "ws.hunt[key]" not in after, "pushHunt still reads the value inside the timer"
