"""Config file writer and the log-format contract."""

import yaml

from dealcourier.config import load_config, set_config_value
from dealcourier.logging_setup import FILE_FORMAT
from dealcourier.web.routers.logs import _parse_line


def test_set_config_value_preserves_comments(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(
        "# leading comment\n"
        'default_model: "old-model"   # trailing comment\n'
        "\n"
        "# another section\n"
        "port: 8000\n",
        encoding="utf-8",
    )
    load_config(str(p))
    set_config_value("default_model", "new-model")

    after = p.read_text(encoding="utf-8")
    assert 'default_model: "new-model"' in after
    assert "# leading comment" in after
    assert "# trailing comment" in after       # inline comment survives
    assert "# another section" in after
    assert yaml.safe_load(after)["port"] == 8000
    assert len(after.splitlines()) == 5        # no lines added or lost


def test_set_config_value_appends_missing_key(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("port: 8000\n", encoding="utf-8")
    load_config(str(p))
    set_config_value("theme", "matrix")
    assert yaml.safe_load(p.read_text(encoding="utf-8"))["theme"] == "matrix"


def test_set_config_value_takes_effect_immediately(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text('theme: "midnight"\n', encoding="utf-8")
    cfg = load_config(str(p))
    set_config_value("theme", "abyss")
    assert cfg.theme == "abyss"                # in-memory, no restart needed


def test_log_format_round_trips_through_the_parser():
    """logging_setup writes it, routers/logs parses it -- they must agree."""
    import logging

    record = logging.LogRecord(
        name="dealcourier.ai.evaluator", level=logging.INFO, pathname="x",
        lineno=1, msg="evaluated listing 42", args=(), exc_info=None,
    )
    record.threadName = "eval-1"
    line = logging.Formatter(FILE_FORMAT, datefmt="%Y-%m-%d %H:%M:%S").format(record)

    parsed = _parse_line(line)
    assert parsed is not None
    assert parsed["level"] == "INFO"
    assert parsed["thread"] == "eval-1"
    assert parsed["logger"] == "dealcourier.ai.evaluator"
    assert parsed["message"] == "evaluated listing 42"


def test_parser_still_accepts_pre_thread_log_lines():
    """Old log files must not vanish from the UI after the format change."""
    legacy = "2026-07-16 20:21:10 | INFO    | dealcourier.scheduler | Scraping ricardo"
    parsed = _parse_line(legacy)
    assert parsed is not None
    assert parsed["thread"] == ""
    assert parsed["message"] == "Scraping ricardo"
