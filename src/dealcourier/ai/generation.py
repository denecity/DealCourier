"""AI generation: search terms, and whole hunts drafted from a description.

This module *creates configuration* from a prompt; the pipeline *judges
listings* against it. They share only the AI client.
"""

import logging
import math

from sqlalchemy import select

from dealcourier import geo
from dealcourier.ai.client import single_message
from dealcourier.ai.prompts import get_prompt, render_prompt
from dealcourier.config import get_config, resolve_prompt_model
from dealcourier.db.engine import get_session
from dealcourier.db.models import Place, SearchItem
from dealcourier.timeutil import utc_now

logger = logging.getLogger("dealcourier.ai.generation")


def get_term_pool(search_item: SearchItem) -> list[str]:
    """The stable candidate pool for a search item, generating it if empty.

    Terms used to be regenerated on every scrape cycle, which made per-term
    effectiveness scoring impossible: a decayed average is meaningless if the
    term it belongs to may not exist next run. (It also burned one AI call per
    cycle for no benefit.) The pool is now generated once and reused; call
    `generate_search_terms(..., merge=True)` to grow it.
    """
    pool = search_item.cached_search_terms or []
    if pool:
        return list(pool)
    logger.info(f"No term pool for '{search_item.name}' yet — generating one")
    return generate_search_terms(search_item)


def generate_search_terms(search_item: SearchItem, merge: bool = True) -> list[str]:
    """Generate search term variations and store them as the candidate pool.

    Uses `terms_model` when set, so search-term generation can target a
    different (e.g. smarter) model than the high-volume listing-eval pass,
    while still using the same OpenAI-compatible backend.

    With `merge=True` (the default) newly generated terms are appended to the
    existing pool rather than replacing it, so accumulated per-term statistics
    survive a regeneration. Pass `merge=False` to start clean.
    """
    prompt = get_prompt("search_generation")
    if prompt is None:
        logger.error("search_generation prompt not found")
        return [search_item.name]

    user_content = render_prompt(
        prompt.user_prompt_template,
        name=search_item.name,
        specific_prompt=search_item.search_terms_specific_prompt or "",
        general_prompt=search_item.search_terms_general_prompt or "",
        specific_count=search_item.search_terms_specific_count,
        general_count=search_item.search_terms_general_count,
    )

    terms_model = resolve_prompt_model("search_generation")
    logger.info(
        f"Generating terms for '{search_item.name}' via model={terms_model}"
    )

    result = single_message(
        system=prompt.system_prompt,
        user_content=user_content,
        model=terms_model,
    )

    if result is None:
        logger.warning(f"Failed to generate search terms for '{search_item.name}'")
        return [search_item.name]

    specific = result.get("specific_search_terms", [])
    general = result.get("general_search_terms", [])
    fresh = [search_item.name] + specific + general
    # Normalise and de-duplicate while preserving order. Term identity is the
    # key for the effectiveness stats, so casing/whitespace drift would silently
    # split one term's history into two.
    fresh = _dedupe_terms(fresh)

    existing = list(search_item.cached_search_terms or []) if merge else []
    added = [t for t in fresh if t.lower() not in {e.lower() for e in existing}]
    terms = existing + added

    session = get_session()
    try:
        item = session.get(SearchItem, search_item.id)
        if item:
            item.cached_search_terms = terms
            item.terms_generated_at = utc_now()
            # Which list each term came from, for get_term_stats.
            kinds = dict((item.config or {}).get("term_kinds") or {})
            kinds.update({t: "general" for t in _dedupe_terms(general)})
            kinds.update({t: "specific" for t in _dedupe_terms(specific)})
            item.config = {**(item.config or {}), "term_kinds": {t: kinds[t] for t in terms if t in kinds}}
            session.commit()
    except Exception as e:
        session.rollback()
        logger.error(f"Failed to cache search terms: {e}")
    finally:
        session.close()

    if merge and existing:
        logger.info(
            f"Term pool for '{search_item.name}': {len(existing)} kept, "
            f"{len(added)} new, {len(terms)} total"
        )
    else:
        logger.info(f"Generated {len(terms)} search terms for '{search_item.name}'")
    return terms


def _dedupe_terms(terms: list) -> list[str]:
    """Strip, drop blanks, and de-duplicate case-insensitively, order-preserving."""
    seen: set[str] = set()
    out: list[str] = []
    for term in terms:
        if not isinstance(term, str):
            continue
        cleaned = " ".join(term.split())
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


# A drafted hunt writes a whole knowledge base, so this call needs far more
# room -- and wall time -- than a per-listing one. It runs once per hunt.
DRAFT_MAX_TOKENS = 8192
DRAFT_TIMEOUT_SECONDS = 300


def draft_hunt(request: str, user_id: int | None) -> dict | None:
    """A free-text request -> the fields of a new hunt (`SearchItemCreate`),
    on top of the preset the model picks. Places it names are found among the
    user's own places, else geocoded. Nothing is stored; None when the AI
    call fails."""
    from dealcourier import users
    from dealcourier.pipeline import presets

    prompt = get_prompt("hunt_drafting")
    if prompt is None:
        logger.error("hunt_drafting prompt not found")
        return None
    home = users.home_place(user_id)
    country = home.country if home else None
    session = get_session()
    try:
        places = {p.label.lower(): p for p in session.scalars(select(Place).where(Place.user_id == user_id))}
        session.expunge_all()
    finally:
        session.close()
    user_content = render_prompt(
        prompt.user_prompt_template, request=request, presets=presets.listing(),
        sources={name: presets.sources(p["config"]["generators"]) for name, p in presets.PRESETS.items()},
        country=country, places=[p.label for p in places.values()])
    cfg = get_config()
    model = resolve_prompt_model("hunt_drafting")
    logger.info(f"Drafting a hunt via model={model}: {request[:120]}")
    result = single_message(
        system=prompt.system_prompt, user_content=user_content, model=model,
        max_tokens=max(cfg.ai_max_tokens, DRAFT_MAX_TOKENS),
        timeout=max(cfg.ai_request_timeout_seconds, DRAFT_TIMEOUT_SECONDS))
    if not isinstance(result, dict):
        logger.warning("Hunt drafting failed")
        return None
    fields = hunt_fields(result, request, places, country)
    logger.info(f"Drafted {fields['preset']} hunt '{fields['name']}' with {len(fields['markers'])} "
                f"markers and {len(fields.get('knowledge_base') or '')} chars of knowledge base")
    return fields


def _text(value) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _list(value) -> list:
    return value if isinstance(value, list) else []


def hunt_fields(data: dict, request: str, places: dict, country: str | None) -> dict:
    """Clamp a model's draft to what the create endpoint accepts, on top of
    its preset: unknown sources, markers and places are dropped, never guessed."""
    from dealcourier.pipeline import metrics, presets
    from dealcourier.pipeline.config import _marker

    name, p = presets.preset(data.get("preset"))
    gens, steps = p["config"]["generators"], p["config"]["components"]
    fields = {"preset": name, "name": _text(data.get("name")) or request.strip()[:60] or "New hunt"}
    chosen = [s for s in _list(data.get("sources")) if s in presets.sources(gens)]
    if chosen:
        fields["platforms"] = list(dict.fromkeys(chosen))
    for key, kind in (("min_price", int), ("max_price", int), ("min_profit", int),
                      ("min_value_factor", float), ("max_distance_km", float)):
        number = _number(data.get(key))
        if number is not None:
            fields[key] = kind(number)
    for key in ("search_terms_specific_count", "search_terms_general_count"):
        number = _number(data.get(key))
        if number is not None:
            fields[key] = max(1, min(int(number), 200))
    for key in ("include_auctions", "include_free"):
        if isinstance(data.get(key), bool):
            fields[key] = data[key]
    for key in ("search_terms_specific_prompt", "search_terms_general_prompt", "eval_hint", "knowledge_base"):
        if _text(data.get(key)):
            fields[key] = _text(data[key])

    criteria = p["fields"].get("property_criteria")
    if criteria is not None:
        given = data.get("criteria") if isinstance(data.get("criteria"), dict) else {}
        criteria = {**criteria, **{k: v for k, v in given.items() if k not in ("areas", "anchors")}}
        if "areas" in gens:
            criteria["areas"] = [a for a in (_area(x, country) for x in _list(data.get("areas"))) if a]
        if "travel" in steps:
            criteria["anchors"] = [a for a in (_anchor(x, places, country)
                                               for x in _list(data.get("places"))) if a]
        fields["property_criteria"] = criteria

    drafted = []
    for raw in _list(data.get("markers")):
        if isinstance(raw, dict) and "photo_markers" not in steps:   # nothing would look
            raw = {**raw, "sources": [s for s in _list(raw.get("sources")) if s != "photos"] or ["text"]}
        if (m := _marker(raw)) is not None:
            drafted.append(m)
    names = {m["name"] for m in drafted}
    fields["markers"] = [_marker(m) for m in p["config"]["markers"] if m["name"] not in names] + drafted
    ratings = [{"name": r["name"], "question": str(r.get("question") or r["name"]),
                "weight": _number(r.get("weight")) or 1.0}
               for r in _list(data.get("ratings"))
               if isinstance(r, dict) and str(r.get("name") or "").isidentifier() and r["name"] != "overall"]
    if ratings:
        fields["ratings"] = ratings
    # Only computed ones: questions are markers, scores ratings.
    drafted_metrics = metrics.validate([{k: v for k, v in raw.items() if k not in ("ask", "question", "weight")}
                                        for raw in _list(data.get("metrics"))
                                        if isinstance(raw, dict) and raw.get("formula")], strict=False)
    if drafted_metrics:
        fields["metrics"] = drafted_metrics
    target = _number(data.get("target_per_day"))
    if target and target > 0:
        fields["decide"] = {"target_per_day": target}
    return fields


def _where(raw, country: str | None) -> tuple[str, dict] | None:
    label = _text(raw.get("place") or raw.get("label")) if isinstance(raw, dict) else None
    hit = geo.resolve(label, country) if label else None
    if label and hit is None:
        logger.info(f"Drafted place not found: {label}")
    return (label, hit) if hit else None


def _area(raw, country: str | None) -> dict | None:
    found = _where(raw, country)
    if found is None:
        return None
    radius = _number(raw.get("radius_km"))
    return {"label": found[0], "lat": found[1]["lat"], "lon": found[1]["lon"],
            "radius_km": min(max(radius or 3.0, 0.5), 60.0)}


def _anchor(raw, places: dict, country: str | None) -> dict | None:
    """One of the user's places by its label, else a new one where the name
    geocodes."""
    if not isinstance(raw, dict):
        return None
    limit = _number(raw.get("max_minutes"))
    own = places.get(str(raw.get("place") or raw.get("label") or "").strip().lower())
    if own is not None:
        return {"label": own.label, "lat": own.lat, "lon": own.lon, "country": own.country,
                "max_minutes": limit}
    found = _where(raw, country)
    return None if found is None else {"label": found[0], "lat": found[1]["lat"], "lon": found[1]["lon"],
                                       "country": found[1].get("country"), "max_minutes": limit}
