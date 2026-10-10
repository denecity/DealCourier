"""MCP server for managing hunts from an assistant instead of the dashboard.

Exposes the operations the Hunts tab performs over stdio MCP, so a hunt can be
written in a chat -- where the whole configuration (thresholds, term guidance,
filter questions, the valuation knowledge base) is drafted in one pass -- and
land directly in the database instead of being copy-pasted field by field.

Deliberately routed through ``web.routers.search_items``: a hunt created here
goes through the same ``SearchItemCreate`` validation and the same persistence
path as one made in the UI, for the reason ``_create_from_draft`` gives -- a
field that starts being emitted is then rejected loudly here rather than
silently dropped.

This runs as its own process and resolves ``config.yaml`` and the database
relative to its working directory, so it must be launched from the project root
(the ``.mcp.json`` entry pins that with ``uv run --directory``). Writing while
DealCourier is running is safe -- SQLite is in WAL mode with a busy timeout --
and a running scheduler picks up new or edited hunts on its next scrape cycle.

Nothing here may write to stdout: that is the MCP transport itself.
"""

import logging
import sys
from typing import NoReturn

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from dealcourier.ai.generation import generate_search_terms
from dealcourier.config import config_path, load_config
from dealcourier.db.engine import get_session, init_db
from dealcourier.db.models import SearchItem
from dealcourier.scheduler.runner import SCRAPERS
from dealcourier.web.routers.search_items import (
    SearchItemCreate,
    SearchItemUpdate,
    _item_to_dict,
    create_search_item,
    list_search_items,
    update_search_item,
)

logger = logging.getLogger("dealcourier.mcp")

mcp = MCPServer(
    "dealcourier",
    instructions=(
        "Manage DealCourier hunts (saved searches for Swiss second-hand "
        "marketplaces). Draft the whole hunt -- thresholds, search-term "
        "guidance, filter questions and the valuation knowledge base -- and "
        "create it in one call. Prices are CHF and reflect the Swiss used "
        "market. Filter questions must be phrased so TRUE means keep the "
        "listing."
    ),
)

# How many pool terms a response shows before truncating. The pool runs to
# hundreds of terms and a tool result is read in full by the model, so the
# count is the useful part and a handful of examples is enough to sanity-check
# that generation produced something sane.
TERM_PREVIEW = 8


def _fail(message: str) -> NoReturn:
    """Refuse the call with a message the caller actually sees.

    ToolError specifically: the SDK treats any other exception as a crash and
    replaces the text with a generic "error executing tool", which would hide
    exactly the part that says how to fix the call. The routers signal failure
    by returning ``{"error": ...}`` instead of raising, because a browser fetch
    reads it as JSON either way -- here that would look like success.
    """
    raise ToolError(message)


def _checked(result: dict) -> dict:
    if isinstance(result, dict) and "error" in result:
        _fail(str(result["error"]))
    return result


def _validate_platforms(platforms: list[str]) -> list[str]:
    """Reject marketplaces that have no scraper, naming the ones that do.

    Worth doing here rather than letting it through: an unknown platform is not
    an error anywhere downstream, the hunt just silently never scrapes that
    marketplace.
    """
    known = sorted(SCRAPERS)
    unknown = [p for p in platforms if p not in known]
    if unknown:
        _fail(f"Unknown marketplace(s): {', '.join(unknown)}. Valid: {', '.join(known)}")
    if not platforms:
        _fail(f"A hunt needs at least one marketplace. Valid: {', '.join(known)}")
    return platforms


def _summary(item: dict) -> dict:
    """The compact view: what a hunt is and what it lets through."""
    pool = item.get("cached_search_terms") or []
    return {
        "id": item["id"],
        "name": item["name"],
        # Home hunts are configured in the dashboard; these tools edit goods
        # hunts, so say which is which rather than presenting a home hunt's
        # empty term pool as a problem.
        "kind": item.get("kind", "goods"),
        "enabled": item["enabled"],
        "platforms": item["platforms"],
        "min_value_factor": item["min_value_factor"],
        "min_profit": item["min_profit"],
        "max_price": item["max_price"],
        "max_distance_km": item["max_distance_km"],
        "include_auctions": item["include_auctions"],
        "include_free": item["include_free"],
        "filter_questions": len(item.get("custom_filters") or []),
        "term_pool_size": len(pool),
        "terms_generated_at": item["terms_generated_at"],
    }


def _detail(item: dict, include_terms: bool) -> dict:
    """The full view, with the term pool summarised unless asked for.

    The pool is hundreds of strings and the knowledge base is ~900 words; both
    are returned verbatim only when they are actually the subject of the call.
    """
    out = dict(item)
    pool = out.pop("cached_search_terms", None) or []
    out["term_pool_size"] = len(pool)
    if include_terms:
        out["term_pool"] = pool
    else:
        out["term_pool_sample"] = pool[:TERM_PREVIEW]
    return out


@mcp.tool()
def list_hunts() -> dict:
    """List every hunt with its thresholds and term-pool size.

    The compact view: use `get_hunt` for one hunt's evaluation hint, valuation
    notes, filter questions and term-generation guidance.
    """
    items = list_search_items()
    return {"count": len(items), "hunts": [_summary(i) for i in items]}


@mcp.tool()
def get_hunt(hunt_id: int, include_terms: bool = False) -> dict:
    """Read one hunt's full configuration.

    Args:
        hunt_id: The hunt's id, as `list_hunts` reports it.
        include_terms: Return the entire search-term pool rather than a count
            and a few examples. Hundreds of strings, so only when the terms
            themselves are the point.
    """
    session = get_session()
    try:
        item = session.get(SearchItem, hunt_id)
        if item is None:
            _fail(f"No hunt with id {hunt_id}")
        return _detail(_item_to_dict(item), include_terms)
    finally:
        session.close()


@mcp.tool()
def create_hunt(
    name: str,
    platforms: list[str] | None = None,
    enabled: bool = True,
    eval_hint: str | None = None,
    knowledge_base: str | None = None,
    custom_filters: list[str] | None = None,
    search_terms_specific_prompt: str | None = None,
    search_terms_general_prompt: str | None = None,
    search_terms_specific_count: int = 50,
    search_terms_general_count: int = 50,
    min_price: int | None = None,
    max_price: int | None = None,
    min_profit: int | None = None,
    min_value_factor: float | None = None,
    max_distance_km: float | None = None,
    include_auctions: bool = True,
    include_free: bool = False,
    allow_duplicate_name: bool = False,
) -> dict:
    """Create a hunt. Everything the Hunts tab asks for, in one call.

    The search-term pool is NOT generated here: the scheduler generates it the
    first time the hunt is scraped. Call `generate_hunt_terms` to do it now and
    see what the pool looks like.

    Args:
        name: Short name for the hunt, e.g. "Bernina sewing machines".
        platforms: Marketplaces to scrape: tutti (broad classifieds), ricardo
            (auctions plus buy-now), anibis (classifieds). Defaults to tutti.
        enabled: Whether the scheduler includes it in scrape cycles.
        eval_hint: A few sentences telling the evaluator what counts as the
            right category and how to price it. This is the single highest-value
            field for alert quality.
        knowledge_base: Long-form markdown reference the model reads before
            pricing each listing: brands, model lineups with typical used prices
            in CHF, what raises or destroys value, condition red flags.
        custom_filters: Yes/no questions answered per listing, each phrased so
            that TRUE means KEEP the listing. All must pass. 2-5 is sensible.
        search_terms_specific_prompt: Guidance for generating precise
            brand/model-level search terms. Describes what to generate, not the
            terms themselves.
        search_terms_general_prompt: Guidance for generating broad
            category-level search terms.
        search_terms_specific_count: How many specific terms to generate. The
            pool is sampled from and unproductive terms are dropped
            automatically, so a large pool costs nothing.
        search_terms_general_count: How many general terms to generate.
        min_price: Ignore listings cheaper than this, in CHF. Usually unset.
        max_price: Ignore listings dearer than this, in CHF.
        min_profit: Require estimated value minus asking price to be at least
            this many CHF. Negative is legitimate ("accept up to 200 over").
        min_value_factor: Require estimated value / asking price to be at least
            this, e.g. 1.5.
        max_distance_km: Reject listings farther than this from the configured
            home postcode. Set it by weight and bulk, not price. Note that it
            also drops listings whose location could not be resolved, so leave
            it unset for anything that ships.
        include_auctions: Include pure auctions. Listings that are both an
            auction and a buy-now always count as buyable.
        include_free: Include giveaways ("zu verschenken"). Usually noise, and a
            price of 0 makes the value factor meaningless.
        allow_duplicate_name: Permit a second hunt with a name already in use.
    """
    platforms = _validate_platforms(list(platforms or ["tutti"]))

    if not (name or "").strip():
        _fail("A hunt needs a name")

    if not allow_duplicate_name:
        existing = [i for i in list_search_items() if i["name"].strip().lower() == name.strip().lower()]
        if existing:
            _fail(
                f"A hunt named '{name}' already exists (id {existing[0]['id']}). "
                f"Use update_hunt to change it, or pass allow_duplicate_name=True."
            )

    created = _checked(create_search_item(SearchItemCreate(
        name=name.strip(),
        enabled=enabled,
        platforms=platforms,
        eval_hint=eval_hint,
        knowledge_base=knowledge_base,
        custom_filters=custom_filters,
        search_terms_specific_prompt=search_terms_specific_prompt,
        search_terms_general_prompt=search_terms_general_prompt,
        search_terms_specific_count=search_terms_specific_count,
        search_terms_general_count=search_terms_general_count,
        min_price=min_price,
        max_price=max_price,
        min_profit=min_profit,
        min_value_factor=min_value_factor,
        max_distance_km=max_distance_km,
        include_auctions=include_auctions,
        include_free=include_free,
    )))

    return {
        "created": _summary(created),
        "note": (
            "The term pool is generated on the first scrape of this hunt; "
            "call generate_hunt_terms to do it now."
        ),
    }


@mcp.tool()
def update_hunt(
    hunt_id: int,
    name: str | None = None,
    platforms: list[str] | None = None,
    enabled: bool | None = None,
    eval_hint: str | None = None,
    knowledge_base: str | None = None,
    custom_filters: list[str] | None = None,
    search_terms_specific_prompt: str | None = None,
    search_terms_general_prompt: str | None = None,
    search_terms_specific_count: int | None = None,
    search_terms_general_count: int | None = None,
    min_price: int | None = None,
    max_price: int | None = None,
    min_profit: int | None = None,
    min_value_factor: float | None = None,
    max_distance_km: float | None = None,
    include_auctions: bool | None = None,
    include_free: bool | None = None,
    clear: list[str] | None = None,
) -> dict:
    """Change fields on an existing hunt. Omitted fields are left alone.

    Because an omitted argument and an explicit null are indistinguishable
    here, a field cannot be emptied by passing null -- name it in `clear`
    instead.

    Args:
        hunt_id: The hunt to change.
        clear: Field names to reset to "no limit" / "unset", e.g.
            ["max_distance_km", "max_price"]. Applied after the other changes.

    See `create_hunt` for what each field means.
    """
    session = get_session()
    try:
        if session.get(SearchItem, hunt_id) is None:
            _fail(f"No hunt with id {hunt_id}")
    finally:
        session.close()

    if platforms is not None:
        platforms = _validate_platforms(list(platforms))

    changes = {
        "name": name.strip() if isinstance(name, str) else None,
        "platforms": platforms,
        "enabled": enabled,
        "eval_hint": eval_hint,
        "knowledge_base": knowledge_base,
        "custom_filters": custom_filters,
        "search_terms_specific_prompt": search_terms_specific_prompt,
        "search_terms_general_prompt": search_terms_general_prompt,
        "search_terms_specific_count": search_terms_specific_count,
        "search_terms_general_count": search_terms_general_count,
        "min_price": min_price,
        "max_price": max_price,
        "min_profit": min_profit,
        "min_value_factor": min_value_factor,
        "max_distance_km": max_distance_km,
        "include_auctions": include_auctions,
        "include_free": include_free,
    }
    changes = {k: v for k, v in changes.items() if v is not None}

    clearable = {
        f for f in SearchItemUpdate.model_fields
        if f not in ("name", "enabled", "platforms")
    }
    for field in clear or []:
        if field not in clearable:
            _fail(f"'{field}' cannot be cleared. Clearable: {', '.join(sorted(clearable))}")
        changes[field] = None

    if not changes:
        _fail("Nothing to change: pass at least one field, or `clear`.")

    updated = _checked(update_search_item(hunt_id, SearchItemUpdate(**changes)))
    return {"updated": _summary(updated), "fields_changed": sorted(changes)}


@mcp.tool()
def generate_hunt_terms(hunt_id: int, replace: bool = False) -> dict:
    """Generate this hunt's search-term pool now, with an AI call.

    Slow (one model call) and normally unnecessary -- the scheduler does it on
    the hunt's first scrape. Worth calling right after creating a hunt to check
    that the term guidance produces sensible terms.

    Args:
        hunt_id: The hunt to generate terms for.
        replace: Discard the existing pool instead of adding to it. Destroys the
            accumulated per-term effectiveness statistics, so the default merges.
    """
    session = get_session()
    try:
        item = session.get(SearchItem, hunt_id)
        if item is None:
            _fail(f"No hunt with id {hunt_id}")
        before = len(item.cached_search_terms or [])
        terms = generate_search_terms(item, merge=not replace)
    finally:
        session.close()

    return {
        "hunt_id": hunt_id,
        "pool_size": len(terms),
        "added": len(terms) - before if not replace else len(terms),
        "sample": terms[:TERM_PREVIEW],
    }


def _print_new_secret() -> None:
    """Generate a path secret and store it, so the remote endpoint can mount.

    Writing it to config.yaml here rather than printing it for a copy-paste is
    deliberate: it is a password, and a password that is pasted around is one
    that ends up in a shell history.
    """
    from dealcourier.config import set_config_value
    from dealcourier.web.mcp_mount import new_secret

    cfg = load_config()
    secret = new_secret()
    set_config_value("mcp_secret", secret)
    host = (cfg.mcp_allowed_hosts or "").split(",")[0].strip() or f"localhost:{cfg.port}"
    scheme = "http" if host.startswith("localhost") else "https"
    print("Saved a new mcp_secret to config.yaml. Restart DealCourier, then add")
    print("this URL as a custom connector in Claude:")
    print()
    print(f"    {scheme}://{host}/mcp/{secret}")
    print()
    print("Treat it like a password: anyone holding it can create and edit hunts.")


def main() -> None:
    """Load config, open the database, then serve MCP over stdio."""
    if "--new-secret" in sys.argv[1:]:
        _print_new_secret()
        return

    # Everything to stderr: stdout carries the protocol, and a single stray
    # line on it breaks the session. The client collects stderr as this
    # server's log, so INFO is worth having there.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    cfg = load_config()
    init_db(cfg.database_path)
    # Which config and database this bound to is the first thing to check when
    # a tool reports hunts that don't match the dashboard.
    logger.info(f"MCP server ready: config={config_path()} db={cfg.database_path}")
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
