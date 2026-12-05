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

Every tool sees only the calling user's hunts. Over HTTP the user comes from
the token in the URL (``web.mcp_mount``); over stdio the process acts as
``DEALCOURIER_USER`` (an email) or, by default, the admin.

Nothing here may write to stdout: that is the MCP transport itself.
"""

import logging
import os
import sys
from datetime import datetime
from typing import NoReturn

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from dealcourier import users
from dealcourier.ai.generation import generate_search_terms
from dealcourier.config import config_path, load_config
from dealcourier.db.engine import get_session, init_db
from dealcourier.connectors import registry
from dealcourier.pipeline import validation
from dealcourier.pipeline.metrics import of as metrics_of
from dealcourier.timeutil import to_naive_utc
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
        "listing. Metrics are figures computed or asked for every listing "
        "(e.g. price per m² = price / living_area_m2), shown on it and "
        "optionally gating it. Call describe_metric_system before writing "
        "metrics, and simulate_hunt to try a change on stored listings before "
        "update_hunt saves it."
    ),
)

# How many pool terms a response shows before truncating. The pool runs to
# hundreds of terms and a tool result is read in full by the model, so the
# count is the useful part and a handful of examples is enough to sanity-check
# that generation produced something sane.
TERM_PREVIEW = 8

# Where web.mcp_mount puts the token's user in the request scope.
USER_SCOPE_KEY = "dealcourier.user_id"


def _fail(message: str) -> NoReturn:
    """Refuse the call with a message the caller actually sees.

    ToolError specifically: the SDK treats any other exception as a crash and
    replaces the text with a generic "error executing tool", which would hide
    exactly the part that says how to fix the call. The routers signal failure
    by returning ``{"error": ...}`` instead of raising, because a browser fetch
    reads it as JSON either way -- here that would look like success.
    """
    raise ToolError(message)


def _user(ctx: Context | None) -> int:
    """Whose hunts this call may see.

    An HTTP request always carries a user: the mount refuses any other. No
    request at all means stdio, a process the owner started themselves.
    """
    try:
        request = ctx.request_context.request if ctx is not None else None
    except ValueError:  # a Context outside a request
        request = None
    if request is not None:
        user_id = request.scope.get(USER_SCOPE_KEY)
        if user_id is None:
            _fail("Not authorised")
        return user_id
    email = os.environ.get("DEALCOURIER_USER")
    session = get_session()
    try:
        user_id = users.user_id_for_email(session, email) if email else users.admin_id(session)
    finally:
        session.close()
    if user_id is None:
        _fail(f"DEALCOURIER_USER={email} is not a known user")
    return user_id


def _own(hunt_id: int, user_id: int) -> None:
    session = get_session()
    try:
        if users.own_hunt(session, user_id, hunt_id) is None:
            _fail(f"No hunt with id {hunt_id}")
    finally:
        session.close()


def _checked(result: dict) -> dict:
    if isinstance(result, dict) and "error" in result:
        _fail(str(result["error"]))
    return result


def _validate_platforms(platforms: list[str]) -> list[str]:
    """Reject marketplaces that have no keyword connector, naming the ones that do.

    Worth doing here rather than letting it through: an unknown platform is not
    an error anywhere downstream, the hunt just silently never scrapes that
    marketplace.
    """
    known = sorted(n for n, c in registry().items() if "text" in c.query_types)
    unknown = [p for p in platforms if p not in known]
    if unknown:
        _fail(f"Unknown marketplace(s): {', '.join(unknown)}. Valid: {', '.join(known)}")
    if not platforms:
        _fail(f"A hunt needs at least one marketplace. Valid: {', '.join(known)}")
    return platforms


def _metric_line(m: dict) -> str:
    """One metric in a line: `price_per_m2 = price / living_area_m2, max 35, pinned`."""
    how = (f"= {m['formula']}" if m["formula"] else f"score, weight {m['weight']:g}" if m["type"] == "score"
           else f"asks ({m['type']}): {m['ask']}")
    rule = m.get("pass") or {}
    gate = ", ".join(f"{k} {', '.join(v) if isinstance(v, list) else v}" for k, v in rule.items())
    return " ".join([m["name"], how]) + (f", pass {gate}" if gate else "") + (", pinned" if m["pin"] else "")


def _summary(item: dict) -> dict:
    """The compact view: what a hunt is and what it lets through."""
    pool = item.get("cached_search_terms") or []
    return {
        "id": item["id"],
        "name": item["name"],
        # Flat hunts are configured in the dashboard; these tools edit item
        # hunts, so say which is which rather than presenting a flat hunt's
        # empty term pool as a problem.
        "preset": item.get("preset"),
        "enabled": item["enabled"],
        "platforms": item["platforms"],
        "min_value_factor": item["min_value_factor"],
        "min_profit": item["min_profit"],
        "max_price": item["max_price"],
        "max_distance_km": item["max_distance_km"],
        "include_auctions": item["include_auctions"],
        "include_free": item["include_free"],
        "filter_questions": len(item.get("custom_filters") or []),
        "metrics": [_metric_line(m) for m in item.get("metrics") or []],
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
def list_hunts(ctx: Context | None = None) -> dict:
    """List your hunts with their thresholds and term-pool size.

    The compact view: use `get_hunt` for one hunt's evaluation hint, valuation
    notes, filter questions and term-generation guidance.
    """
    items = list_search_items(user_id=_user(ctx))
    return {"count": len(items), "hunts": [_summary(i) for i in items]}


@mcp.tool()
def get_hunt(hunt_id: int, include_terms: bool = False, ctx: Context | None = None) -> dict:
    """Read one hunt's full configuration.

    Includes version_id and metric_problems (e.g. a metric naming a deleted
    anchor). Args:
        hunt_id: The hunt's id, as `list_hunts` reports it.
        include_terms: Return the entire search-term pool rather than a count
            and a few examples. Hundreds of strings, so only when the terms
            themselves are the point.
    """
    session = get_session()
    try:
        item = users.own_hunt(session, _user(ctx), hunt_id)
        if item is None:
            _fail(f"No hunt with id {hunt_id}")
        out = _detail(_item_to_dict(item), include_terms)
        _, problems = validation.audit(metrics_of(item), validation.Scope.of(item), metrics_of(item))
        out["metric_problems"] = problems
        return out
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
    metrics: list[dict] | None = None,
    validate_only: bool = False,
    ctx: Context | None = None,
) -> dict:
    """Create an item hunt in one call: search, valuation, filters, metrics.

    The term pool is generated on the first scrape (or now, with
    generate_hunt_terms). For the metric language (functions, variables,
    report keys, every metric field, examples) call describe_metric_system
    first; invalid metrics are rejected with the fix in the message.

    Args:
        platforms: tutti, ricardo, anibis, ebay (API key needed), kleinanzeigen (EUR). Default tutti.
        eval_hint: What counts as the right thing and how to price it; the field that matters most.
        knowledge_base: Markdown the model reads before pricing: models, used CHF prices, red flags.
        custom_filters: Yes/no questions, TRUE = keep. All must pass.
        search_terms_*_prompt: Guidance for brand/model-level and category-level search terms.
        min_price, max_price, min_profit, min_value_factor, max_distance_km, include_auctions,
            include_free: Threshold gates, stored as metrics. max_distance_km drops unlocated listings.
        metrics: Added to the preset's (same name replaces). See describe_metric_system.
        validate_only: Check everything and return the normalised config and warnings; save nothing.
    """
    platforms = _validate_platforms(list(platforms or ["tutti"]))
    user_id = _user(ctx)

    if not (name or "").strip():
        _fail("A hunt needs a name")

    if not allow_duplicate_name and not validate_only:
        existing = [i for i in list_search_items(user_id=user_id) if i["name"].strip().lower() == name.strip().lower()]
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
        metrics=metrics,
    ), user_id=user_id, validate_only=validate_only))
    if validate_only:
        return {"valid": True, "would_create": _detail(created["config"], False),
                "warnings": created["warnings"]}

    return {
        "created": _summary(created),
        "version_id": created.get("version_id"),
        "warnings": created.get("warnings") or [],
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
    metrics: list[dict] | None = None,
    add_metrics: list[dict] | None = None,
    remove_metrics: list[str] | None = None,
    decide: dict | None = None,
    display: list[str] | None = None,
    views: list[dict] | None = None,
    term_decay: float | None = None,
    term_min_observations: int | None = None,
    clear: list[str] | None = None,
    validate_only: bool = False,
    revert_to: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """Change a hunt; omitted fields stay. Every saved change is a version.

    Try changes on stored listings first with simulate_hunt; the metric
    language and every field (decide, display, views, pin, ...) are in
    describe_metric_system.

    Args:
        metrics: The WHOLE metric list, replacing the current one.
        add_metrics: Metrics to add (same name replaces); the rest are kept.
        remove_metrics: Metric names to remove.
        decide: {"min_rank": n} or {"target_per_day": n}.
        clear: Field names to unset (null cannot be passed), e.g. ["max_price"].
        validate_only: Run every check, return the normalised config and warnings, save nothing.
        revert_to: A version_id from list_hunt_versions: restore that configuration exactly.
    Other fields as in create_hunt.
    """
    user_id = _user(ctx)
    _own(hunt_id, user_id)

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
        "metrics": metrics,
        "add_metrics": add_metrics,
        "remove_metrics": remove_metrics,
        "decide": decide,
        "display": display,
        "views": views,
        "term_decay": term_decay,
        "term_min_observations": term_min_observations,
        "revert_to": revert_to,
    }
    changes = {k: v for k, v in changes.items() if v is not None}
    if revert_to is not None and len(changes) > 1:
        _fail("revert_to restores a whole version: pass it alone")

    clearable = {
        f for f in SearchItemUpdate.model_fields
        if f not in ("name", "enabled", "platforms", "metrics", "add_metrics", "remove_metrics", "revert_to")
    }
    for field in clear or []:
        if field not in clearable:
            _fail(f"'{field}' cannot be cleared. Clearable: {', '.join(sorted(clearable))}")
        changes[field] = None

    if not changes:
        _fail("Nothing to change: pass at least one field, or `clear`.")

    updated = _checked(update_search_item(hunt_id, SearchItemUpdate(**changes), user_id=user_id,
                                          validate_only=validate_only))
    if validate_only:
        return {"valid": True, "would_be": _detail(updated["config"], False),
                "warnings": updated["warnings"], "version_id": updated["version_id"]}
    return {"updated": _summary(updated), "fields_changed": sorted(changes),
            "version_id": updated.get("version_id"), "version_created": updated.get("version_created"),
            "warnings": updated.get("warnings") or []}


@mcp.tool()
def generate_hunt_terms(hunt_id: int, replace: bool = False, ctx: Context | None = None) -> dict:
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
        item = users.own_hunt(session, _user(ctx), hunt_id)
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


# ─── Metric system and analytics (docs/mcp-analytics-spec.md) ──────
# Read and simulate are free; only update_hunt, create_hunt and
# label_evaluation write.

def _when(value: str | None, name: str):
    if value is None:
        return None
    try:
        return to_naive_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        _fail(f"{name} must be an ISO date or datetime, e.g. 2026-10-01 or 2026-10-01T08:00")


def _with_hunt(ctx, hunt_id: int, fn):
    """Run fn(session, hunt) on the caller's hunt; analytics errors as tool errors."""
    from dealcourier.analytics import AnalyticsError
    from dealcourier.pipeline.describe import DescribeError

    user_id = _user(ctx)
    session = get_session()
    try:
        hunt = users.own_hunt(session, user_id, hunt_id)
        if hunt is None:
            _fail(f"No hunt with id {hunt_id}")
        return fn(session, hunt, user_id)
    except (AnalyticsError, DescribeError) as e:
        _fail(str(e))
    finally:
        session.close()


@mcp.tool()
def describe_metric_system(hunt_id: int | None = None, kind: str | None = None, name: str | None = None,
                           ctx: Context | None = None) -> dict:
    """The formula language and metric fields, generated from the registry the
    validator uses. Call this before writing metrics.

    No args: every function, variable and location-report key (signature, one
    line), the metric object schema, hunt fields (decide, display, views,
    calibration, alert_guarantees, term_tuning), the grammar with null
    handling, and worked examples. With hunt_id: only what that hunt can use,
    plus its anchors (place_id, label), areas, metrics and any problems.

    Args:
        kind: function | variable | report_key | metric | marker.
        name: One entry in full, with its example.
    """
    from dealcourier.pipeline.describe import DescribeError, describe

    if hunt_id is None:
        try:
            return describe(None, kind, name)
        except DescribeError as e:
            _fail(str(e))
    return _with_hunt(ctx, hunt_id, lambda s, h, u: describe(h, kind, name))


@mcp.tool()
def list_hunt_versions(hunt_id: int, ctx: Context | None = None) -> dict:
    """A hunt's configuration history, newest first: version_id, when, who,
    and what changed. update_hunt(revert_to=version_id) restores one."""
    from dealcourier.db import versions

    return _with_hunt(ctx, hunt_id, lambda s, h, u: {
        "hunt_id": h.id, "current": versions.current_id(s, h.id), "versions": versions.history(s, h.id)})


@mcp.tool()
def get_hunt_stats(hunt_id: int, since: str | None = None, until: str | None = None,
                   group_by: str | None = None, ctx: Context | None = None) -> dict:
    """What a hunt is doing, as aggregates (no listings): the funnel per
    pipeline stage with what each lost; per gate evaluated/passed/failed/
    unknown and what it alone eliminated (never_fails flagged); per metric
    distributions; score histograms (buckets of 5) and passes above the
    threshold per day; alerts by day and platform with label precision;
    errors with an example listing id; model use.

    Args:
        since, until: ISO dates; default the last 14 days.
        group_by: day | platform | area | term, splits funnel and alert counts.
    """
    from dealcourier import analytics

    a, b = _when(since, "since"), _when(until, "until")
    return _with_hunt(ctx, hunt_id, lambda s, h, u: analytics.stats(s, h, a, b, group_by))


@mcp.tool()
def list_evaluations(hunt_id: int, where: str | None = None, failed_gate: str | None = None,
                     stage_reached: str | None = None, alerted: bool | None = None, label: str | None = None,
                     since: str | None = None, until: str | None = None, fields: list[str] | None = None,
                     sort: str | None = None, order: str = "desc", limit: int = 20, cursor: str | None = None,
                     ctx: Context | None = None) -> dict:
    """Evaluated listings of a hunt, filtered, with only the fields asked for.

    Args:
        where: A filter in the formula language over metric names, e.g.
            "overall >= 50 and overall < 60" (also platform, label, alerted, stage).
        failed_gate: Only listings this gate rejects.
        stage_reached: A component name, or alerted.
        label: good | bad | maybe | unrated.
        fields: Metric names plus id, url, title, platform, price, first_seen, reasoning,
            failed_gates, photos, rank, state, stage, label, alerted, reject_reason. Default: id,
            title, url, price, pinned metrics, overall, failed_gates.
        sort, order: A field; asc | desc (default desc).
        limit, cursor: Page size (max 100) and next_cursor from the previous page.
    Each row says its evaluation_id, config_version and whether it was judged
    under the current configuration.
    """
    from dealcourier import analytics

    a, b = _when(since, "since"), _when(until, "until")
    return _with_hunt(ctx, hunt_id, lambda s, h, u: analytics.list_evaluations(
        s, h, where, failed_gate, stage_reached, alerted, label, a, b, fields, sort, order, limit, cursor))


@mcp.tool()
def get_evaluation(evaluation_id: int, include: list[str] | None = None, ctx: Context | None = None) -> dict:
    """One evaluation in full: every metric's value and gate verdict, all
    failed gates, label, config version.

    Args:
        evaluation_id: From list_evaluations.
        include: Any of reasoning, photos, raw_listing, report (the location report,
            which shows the report keys in practice), stage_log.
    """
    from dealcourier import analytics
    from dealcourier.db.models import Judgement

    session = get_session()
    try:
        judged = session.get(Judgement, evaluation_id)
        hunt_id = judged.hunt_id if judged is not None else None
    finally:
        session.close()
    if hunt_id is None:
        _fail(f"No evaluation {evaluation_id}")
    return _with_hunt(ctx, hunt_id, lambda s, h, u: analytics.get_evaluation(s, h, evaluation_id, include))


@mcp.tool()
def simulate_hunt(hunt_id: int, changes: dict, sample: str = "recent", limit: int = 200,
                  rerun: str = "cheap", confirm_cost: bool = False, ctx: Context | None = None) -> dict:
    """Dry run: apply a change to stored listings and report what would
    differ. Saves nothing.

    Returns the validation result and warnings, which stage outputs the change
    makes stale, before/after counts (alerts, alerts per day, precision where
    labelled), flip lists (newly alerting / no longer alerting, with the gate
    or score that changed) and the distribution of each new or changed metric.

    Args:
        changes: As update_hunt's arguments, partial, e.g. {"add_metrics": [...]}
            or {"decide": {"min_rank": 55}}.
        sample: recent | alerted | near_threshold | labelled (last 90 days).
        limit: Listings to replay (max 1000).
        rerun: cheap (default): no model calls, stored outputs; full: rerun the model stages
            the change makes stale. Above the model-call budget it asks for confirm_cost=true.
    """
    from dealcourier import analytics

    return _with_hunt(ctx, hunt_id, lambda s, h, u: analytics.simulate(
        s, h, changes, u, sample, limit, rerun, confirm_cost))


@mcp.tool()
def label_evaluation(evaluation_id: int, label: str, reason: str | None = None, tags: list[str] | None = None,
                     ctx: Context | None = None) -> dict:
    """Record whether a listing was actually wanted: good | bad | maybe. The
    latest label wins; rejected listings can be labelled too ("should have
    alerted"). Tags group misfires by cause; list_labels suggests them from
    the hunt's gates. With 30+ labels a suggested rank threshold is stored
    in calibration.suggested (applied only via update_hunt)."""
    from dealcourier import analytics
    from dealcourier.db.models import Judgement

    session = get_session()
    try:
        judged = session.get(Judgement, evaluation_id)
        found = (judged.hunt_id, judged.listing_id) if judged is not None else None
    finally:
        session.close()
    if found is None:
        _fail(f"No evaluation {evaluation_id}")
    return _with_hunt(ctx, found[0], lambda s, h, u: analytics.add_label(
        s, h, found[1], label, reason, tags, u, "mcp", evaluation_id))


@mcp.tool()
def list_labels(hunt_id: int, since: str | None = None, ctx: Context | None = None) -> dict:
    """A hunt's feedback labels (latest per listing), precision among alerts,
    missed good listings, tag counts, suggested tags and the calibration."""
    from dealcourier import analytics

    a = _when(since, "since")
    return _with_hunt(ctx, hunt_id, lambda s, h, u: analytics.list_labels(s, h, a))


@mcp.tool()
def get_term_stats(hunt_id: int, since: str | None = None, sort: str = "alerts", limit: int = 50,
                   ctx: Context | None = None) -> dict:
    """Which search terms earn their place: per term its sampling weight,
    times searched, hits, new listings, listings passing gates, alerts, good
    labels, last searched and whether it is retired (out of the pool), plus
    pool totals and the share of alerts from the top 10. Hunts searching by
    area get the same per area.

    Args:
        since: ISO date; default the last 30 days.
        sort: alerts | hits | new_listings | weight.
    """
    from dealcourier import analytics

    a = _when(since, "since")
    return _with_hunt(ctx, hunt_id, lambda s, h, u: analytics.term_stats(s, h, a, sort, limit))


def main() -> None:
    """Load config, open the database, then serve MCP over stdio."""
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
