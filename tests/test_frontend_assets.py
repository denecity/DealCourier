"""Guards for the parts of the frontend that fail silently.

Nothing here renders a page. These check the two failure modes that produced a
broken-looking dashboard without a single error in the console or the log:

* a stale cached stylesheet applied to new markup, which looks exactly like
  broken CSS — new controls unstyled while old ones are fine;
* two chart series resolving to the same colour, because several themes set
  `--accent` equal to one of the named colours.
"""

import re
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[1] / "src/dealcourier/web/frontend"
INDEX = FRONTEND / "templates/index.html"
THEMES = FRONTEND / "static/css/themes.css"
CHARTS = FRONTEND / "static/js/charts.js"

SERIES_VARS = ("blue", "green", "yellow", "red")


def theme_palettes() -> dict[str, dict[str, str]]:
    """Every theme's colour variables, keyed by theme name."""
    css = THEMES.read_text(encoding="utf-8")
    palettes = {}
    for match in re.finditer(r"([^{}]*)\{([^{}]*)\}", css):
        selector = match.group(1).strip().splitlines()[-1].strip()
        values = {
            k.strip(): v.strip()
            for k, v in re.findall(r"--([\w-]+)\s*:\s*([^;]+);", match.group(2))
        }
        if "accent" in values:
            palettes[selector] = values
    return palettes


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


# ─── Chart colours ────────────────────────────────────────────────────────

def test_the_chart_palette_never_uses_the_theme_accent():
    """cyberpunk's --accent IS --yellow and matrix's IS --green, so a series on
    accent renders identically to one of its neighbours. Two lines the same
    colour was shipped once."""
    source = CHARTS.read_text(encoding="utf-8")
    palette = re.search(r"const CHART_COLOURS = \[(.*?)\]", source, re.S)
    assert palette, "CHART_COLOURS not found"
    assert "--accent" not in palette.group(1)


def test_the_chart_palette_only_names_variables_every_theme_defines():
    source = CHARTS.read_text(encoding="utf-8")
    palette = re.search(r"const CHART_COLOURS = \[(.*?)\]", source, re.S).group(1)
    used = set(re.findall(r"var\(--([\w-]+)\)", palette))

    for name, values in theme_palettes().items():
        missing = used - values.keys()
        assert not missing, f"{name} does not define {sorted(missing)}"


@pytest.mark.parametrize("theme", sorted(theme_palettes()))
def test_series_colours_are_distinct_within_every_theme(theme):
    """Adding a theme that reuses one hex for two of these would silently make
    a multi-series chart unreadable."""
    values = theme_palettes()[theme]
    present = {k: values[k] for k in SERIES_VARS if k in values}
    duplicated = {
        v for v in present.values() if list(present.values()).count(v) > 1
    }
    assert not duplicated, f"{theme} reuses {duplicated} across {sorted(present)}"


def test_no_series_in_a_multi_series_chart_repeats_a_colour():
    """The rendering code picks colours by index; overlapping indices would put
    two series on the same line colour regardless of the theme."""
    # Every module, rather than a hardcoded pair -- the screens were renamed
    # once already and the list silently pointed at deleted files.
    for path in sorted((FRONTEND / "static/js").glob("*.js")):
        source = path.read_text(encoding="utf-8")
        # Each series array literal: [{ name: ..., colour: ... }, ...]
        for block in re.findall(r"\[\s*(\{\s*name:.*?)\]\s*,\s*\{", source, re.S):
            colours = re.findall(r"colour:\s*([^,]+),", block)
            assert len(colours) == len(set(colours)), \
                f"{path.name} reuses a colour in one chart: {colours}"


# ─── Slider ranges ────────────────────────────────────────────────────────

def js(name: str) -> str:
    return (FRONTEND / "static/js" / name).read_text(encoding="utf-8")


def test_hunt_sliders_stretch_to_cover_the_stored_value():
    """A stored value outside the designed range is clamped the moment the
    slider renders, and saving writes the clamped number back. A real hunt had
    min_value_factor 0.2 against a 1-4 track and min_profit -200 against 0-1000:
    opening the tab would have raised the bar to 1.0 and the discount to 0."""
    source = js("hunts.js")
    body = source[source.index("function slider("):source.index("function renderHuntSettings(")]
    assert "Math.min(min, value)" in body, "slider cannot reach below its designed min"
    assert "Math.max(max, value)" in body, "slider cannot reach above its designed max"


def test_editing_a_hunt_setting_never_repaints_the_whole_screen():
    """renderHuntDetail() rebuilds #hunts-root, and #hunt-tab-body — the element
    that actually scrolls — goes with it. Four handlers called it on every
    change, so adjusting a slider or flipping a toggle threw you back to the top
    of the tab. Each of these must update in place instead."""
    source = js("hunts.js")
    handlers = [
        "markDirty", "markDirtyField", "markDirtyQuiet", "toggleHuntFlag",
        "toggleHuntMarket", "setQuestions", "editFilterQuestion",
    ]
    for name in handlers:
        match = re.search(
            r"^function " + name + r"\(.*?\n\}", source, re.M | re.S
        )
        assert match, f"{name} not found in hunts.js"
        assert "renderHuntDetail(" not in match.group(0), (
            f"{name} repaints the screen, which resets the settings scroll"
        )


def test_a_debounced_hunt_save_captures_its_value_before_the_timer():
    """Hunt settings save live on a debounce. Reading `huntDraft` inside the
    timer instead of before it meant that opening another hunt during the
    debounce sent THAT hunt's value to THIS hunt's id — it renamed one hunt to
    another's name in testing. Both the id and the value must be captured in the
    synchronous part."""
    source = js("hunts.js")
    body = re.search(r"^function pushHunt\(.*?\n\}", source, re.M | re.S)
    assert body, "pushHunt not found"
    before, _, after = body.group(0).partition("setTimeout")

    assert "const id = openHuntId" in before, "hunt id read late"
    assert "const value = huntDraft[key]" in before, "field value read late"
    assert "huntDraft" not in after, "pushHunt still reads huntDraft inside the timer"


def test_the_value_factor_filter_reaches_below_one():
    """91% of observed value factors are below 1.0. A filter that starts at
    1.0x hides almost the entire dataset and reads as a broken screen."""
    source = js("deals.js")
    row = [l for l in source.splitlines() if "'minFactor'" in l]
    assert row, "min value factor filter not found"
    numbers = re.findall(r"'minFactor',\s*([\d.]+),\s*([\d.]+)", " ".join(row))
    assert numbers, "could not read the minFactor range"
    low, high = (float(n) for n in numbers[0])
    assert low == 0, f"filter floor is {low}, so sub-1.0 factors are unreachable"
    assert high >= 10, f"filter ceiling is {high}, too low to isolate high-value finds"
