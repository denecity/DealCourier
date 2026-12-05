"""Configuration loading and validation."""

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv

logger = logging.getLogger("dealcourier.config")

# Which config keys drive each prompt's model, in fallback order: the first
# non-empty one wins. The Prompts tab edits the first key of each chain, so
# this has to stay in sync with DEFAULT_PROMPTS.
PROMPT_MODEL_CHAINS = {
    # A hunt's own model and vision model come first (pipeline/config.models).
    "listing_extract": ("default_model",),
    "listing_judge": ("default_model",),
    "search_generation": ("terms_model", "default_model"),
    "hunt_drafting": ("search_item_model", "terms_model", "default_model"),
    # No fallback: the evaluation model usually cannot see, and silently
    # sending photos to it would fail on every listing.
    "photo_markers": ("vision_model",),
}


# The two themes the redesign ships: Ink (dark) and Paper (warm light). The
# API rejects anything else, so a stale config.yaml naming one of the old eight
# falls back to the default rather than rendering an undefined palette.
VALID_THEMES = ("dark", "light")
DEFAULT_THEME = "dark"


def resolve_model(*keys: str) -> str:
    """Return the first non-empty model id among the given config keys."""
    cfg = get_config()
    for key in keys:
        value = getattr(cfg, key, "")
        if value:
            return value
    return ""


def prompt_model_key(prompt_name: str) -> str | None:
    """The config key the UI edits for a given prompt, if it has one."""
    chain = PROMPT_MODEL_CHAINS.get(prompt_name)
    return chain[0] if chain else None


def resolve_prompt_model(prompt_name: str) -> str:
    """The model id a given prompt will actually run on."""
    return resolve_model(*PROMPT_MODEL_CHAINS.get(prompt_name, ()))


@dataclass
class Config:
    # ─── Secrets ──────────────────────────────────────
    # A single API key + base URL for any OpenAI-compatible backend.
    # Examples:
    #   OpenAI:      base_url = "https://api.openai.com/v1"
    #   OpenRouter:  base_url = "https://openrouter.ai/api/v1"
    #   DeepSeek:    base_url = "https://api.deepseek.com/v1"
    api_key: str = ""
    base_url: str = "https://openrouter.ai/api/v1"

    # ─── UI ──────────────────────────────────────
    # Dashboard colour theme. Set from the picker in the top-right of the web
    # UI, which writes the choice back here so it follows you across browsers
    # and machines rather than living in one browser's localStorage.
    theme: str = "dark"

    # ─── Server ──────────────────────────────────────
    host: str = "127.0.0.1"
    port: int = 8000

    # ─── Sign-in (Google) ──────────────────────────────────────
    # Google OAuth credentials for the dashboard login. Create them at
    # console.cloud.google.com -> APIs & Services -> Credentials -> OAuth
    # client ID -> Web application, with this redirect URI:
    #     https://<your public host>/auth/callback
    # Empty client id/secret means sign-in is NOT configured, and every
    # non-local request is refused -- fail closed, because the alternative is
    # a dashboard that silently serves itself to the internet.
    google_client_id: str = ""
    google_client_secret: str = ""
    # Comma-separated addresses permitted to sign in. Matched against the
    # verified email on the Google account; anyone else is refused after a
    # successful Google login. Empty means nobody, again by design.
    allowed_emails: str = ""
    # Signs the session cookie. Generated and persisted on first start if
    # empty. Changing it signs everyone out.
    session_secret: str = ""
    # Requests arriving with a localhost Host header skip sign-in. The app
    # binds 127.0.0.1, and the tunnel forwards the public hostname, so this
    # cannot be reached from outside -- but it does mean anyone with a shell
    # on this machine reaches the dashboard.
    allow_local_without_login: bool = True

    # ─── Remote MCP endpoint ──────────────────────────────────────
    # Serves the hunt-management tools over HTTP at /mcp/<token>, one token
    # per user, issued from the user badge in the dashboard.
    # Host headers the MCP endpoint will answer to, comma-separated. The SDK
    # rejects unknown ones as DNS-rebinding attempts, and a tunnel forwards the
    # public hostname, so the public name has to be listed here or every
    # request 421s. localhost is always allowed.
    mcp_allowed_hosts: str = ""
    database_path: str = "data/dealcourier.db"
    log_file: str = "logs/dealcourier.log"
    log_level: str = "INFO"

    # ─── Scheduler ──────────────────────────────────────
    # Background threads that evaluate scraped listings while scraping
    # continues. More threads finish a batch sooner but issue more concurrent
    # AI requests -- raise only if your provider's rate limit allows it.
    eval_workers: int = 2

    # ─── AI / Evaluation ──────────────────────────────────────
    # All calls go to the same OpenAI-compatible backend (api_key / base_url).
    # `default_model` judges listings for every hunt without its own model.
    # `terms_model` optionally routes the low-frequency search-term generation
    # to a different (e.g. smarter) model on the same backend.
    # `search_item_model` routes "Describe a hunt" (writes a whole hunt
    # config plus a long knowledge base, so it benefits most from a strong
    # model). Each falls back to the previous one when left empty:
    #   search_item_model -> terms_model -> default_model
    default_model: str = "deepseek-v4-flash"
    terms_model: str = "z-ai/glm-5.2"
    search_item_model: str = ""
    # Vision-capable model on the same backend, for photo markers. No
    # fallback: empty turns them off for every hunt without its own.
    vision_model: str = ""
    image_analysis_max_images: int = 6

    ai_max_tokens: int = 4096
    ai_request_timeout_seconds: int = 60

    # ─── Scraper: Global ──────────────────────────────────────
    # Each connector paces itself between its own floor (`min_gap` on the
    # connector class) and five minutes; see scheduler/runner.py.
    request_timeout_seconds: int = 30

    # ─── Scraper: Ricardo ──────────────────────────────────────
    # Whether auctions and free listings are kept is decided per search item
    # (include_auctions / include_free), not globally. This bound only stops
    # auctions that end too soon to act on from being stored at all.
    # Auctions ending further out than this are skipped. A lot closing in three
    # weeks is not something to act on now, and storing it means its price is a
    # current bid that will have moved by the time it matters.
    # 0 = keep auctions however far out they end.
    ricardo_auction_max_hours: float = 72.0

    # ─── Scraper: eBay ──────────────────────────────────────
    # eBay forbids scraping; it is read through its official Browse API with an
    # application keyset from developer.ebay.com (Production "App ID" and
    # "Cert ID"). Empty = eBay is off. The marketplace sets which site's prices
    # and currency are shown, and only items shipping to its country are kept.
    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    ebay_marketplace: str = "EBAY_CH"

    # ─── Location ──────────────────────────────────────
    # Master switch for the location report (noise, transit class, commutes,
    # building register, amenities). All free federal / OSM services.
    geo_lookups_enabled: bool = True
    overpass_url: str = "https://overpass-api.de/api/interpreter"

    # ─── Analytics ─────────────────────────────────────
    # simulate_hunt with rerun="full" asks before making more model calls
    # than this (the MCP tool then needs confirm_cost=true).
    simulate_model_budget: int = 50

    # ─── Email alerts (Homegate, Comparis) ──────────────────────────────
    # Homegate and Comparis block automated access, but both send saved-search
    # alert emails. DealCourier reads those from a dedicated mailbox over IMAP
    # -- read-only, nothing is deleted or marked -- and imports the listings.
    # For Gmail: turn on 2-Step Verification, create an App password, and use
    # it here. Empty user or password = the importer is off.
    mail_alert_user: str = ""
    mail_alert_password: str = ""
    mail_alert_imap_host: str = "imap.gmail.com"

    # ─── Notifications ──────────────────────────────────────
    # Alerts are web push to the devices each user turned them on for
    # (Settings → Alerts), from the hunts they follow (Alert me, in a hunt's
    # Settings); there is no switch here. This key signs every push
    # (VAPID), as raw base64url. Generated and persisted on first use if empty.
    # Changing it orphans every device until the app is next opened on it.
    vapid_private_key: str = ""


_config: Config | None = None
_config_path: Path | None = None


def _resolve_env_vars(value: str) -> str:
    """Resolve ${ENV_VAR} references in config values."""
    if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
        env_var = value[2:-1]
        return os.environ.get(env_var, "")
    return value


def load_config(config_path: str | None = None) -> Config:
    """Load configuration from YAML file and environment variables."""
    global _config, _config_path

    load_dotenv()

    cfg = Config()

    # Try loading YAML config
    if config_path is None:
        config_path = os.environ.get("DEALCOURIER_CONFIG", "config.yaml")

    path = Path(config_path)
    _config_path = path
    if path.exists():
        with open(path) as f:
            data = yaml.safe_load(f) or {}

        for key, value in data.items():
            if hasattr(cfg, key):
                resolved = _resolve_env_vars(value) if isinstance(value, str) else value
                # Cast to the correct type based on the default
                default = getattr(cfg, key)
                try:
                    if isinstance(default, bool):
                        setattr(cfg, key, bool(resolved))
                    elif isinstance(default, int):
                        setattr(cfg, key, int(resolved))
                    elif isinstance(default, float):
                        setattr(cfg, key, float(resolved))
                    else:
                        setattr(cfg, key, resolved)
                except (ValueError, TypeError):
                    setattr(cfg, key, resolved)

    # Environment variables always take precedence
    env_overrides = {
        "API_KEY": "api_key",
        "BASE_URL": "base_url",
        "DEALCOURIER_HOST": "host",
        "DEALCOURIER_PORT": "port",
        "DEALCOURIER_DB": "database_path",
        "MAIL_ALERT_PASSWORD": "mail_alert_password",
        "EBAY_CLIENT_SECRET": "ebay_client_secret",
    }
    for env_var, attr in env_overrides.items():
        env_val = os.environ.get(env_var)
        if env_val:
            current = getattr(cfg, attr)
            if isinstance(current, int):
                setattr(cfg, attr, int(env_val))
            else:
                setattr(cfg, attr, env_val)

    _config = cfg
    return cfg


def get_config() -> Config:
    """Get the current config, loading if needed."""
    if _config is None:
        return load_config()
    return _config


def config_path() -> Path:
    """Path of the YAML config file this process actually loaded.

    Tracks the path `load_config()` was given rather than re-deriving it, so an
    explicit `load_config("other.yaml")` doesn't end up writing changes back to
    the default `config.yaml`.
    """
    if _config_path is not None:
        return _config_path
    return Path(os.environ.get("DEALCOURIER_CONFIG", "config.yaml"))


# Values that must never be written back into config.yaml in plain form by
# anything other than an explicit user action, and never read back out to a
# client. Kept here so the API layer can't forget.
SECRET_KEYS = frozenset({
    "api_key",
    "vapid_private_key",
    "google_client_secret",
    "session_secret",
    "mail_alert_password",
    "ebay_client_secret",
})


def _loggable(key: str, value) -> str:
    """Never let a secret reach the log file, which the UI renders verbatim."""
    return "****" if key in SECRET_KEYS else repr(value)


def _yaml_scalar(value) -> str:
    """Render a Python value as the YAML scalar to write into config.yaml."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return '"' + str(value).replace('"', '\\"') + '"'


def set_config_value(key: str, value) -> None:
    """Update a config value in memory and persist it to config.yaml.

    Rewrites only the one line that defines `key`, preserving the file's
    comments, ordering and formatting -- a YAML round-trip through PyYAML
    would strip every comment in the file, and those comments are the only
    documentation of what each knob does.

    Accepts str/bool/int/float; the value is coerced to the type of the
    existing default so a "true" from a JSON body lands as a real bool.
    """
    cfg = get_config()
    if not hasattr(cfg, key):
        raise ValueError(f"Unknown config key: {key}")

    current = getattr(cfg, key)
    # bool before int: bool is a subclass of int in Python.
    if isinstance(current, bool):
        if isinstance(value, str):
            value = value.strip().lower() in ("1", "true", "yes", "on")
        else:
            value = bool(value)
    elif isinstance(current, int):
        value = int(value)
    elif isinstance(current, float):
        value = float(value)
    else:
        value = str(value)

    setattr(cfg, key, value)

    path = config_path()
    if not path.exists():
        logger.warning(
            f"{path} not found -- {key} updated in memory only, "
            f"it will revert on restart"
        )
        return

    pattern = re.compile(
        rf"^(?P<head>\s*{re.escape(key)}\s*:\s*)(?P<value>.*?)(?P<comment>\s+#.*)?$"
    )
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)

    for i, line in enumerate(lines):
        match = pattern.match(line.rstrip("\r\n"))
        if match is None:
            continue
        newline = line[len(line.rstrip("\r\n")):]  # keep the original line ending
        lines[i] = (
            f"{match.group('head')}{_yaml_scalar(value)}"
            f"{match.group('comment') or ''}{newline}"
        )
        path.write_text("".join(lines), encoding="utf-8")
        logger.info(f"Config updated: {key} = {_loggable(key, value)}")
        return

    # Key isn't in the file yet (user trimmed it, or it postdates their config)
    tail = "" if not lines or lines[-1].endswith(("\n", "\r")) else "\n"
    lines.append(f'{tail}{key}: "{value}"\n')
    path.write_text("".join(lines), encoding="utf-8")
    # Masked like the in-place branch above: this one used to log the raw
    # value, which put any newly-appended secret straight into the log file --
    # and the Logs tab renders that verbatim to anyone who can reach the app.
    logger.info(f"Config updated: {key} = {_loggable(key, value)} (appended to {path})")
