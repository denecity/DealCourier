"""AI generation: search terms and full search-item drafts.

Split out of `evaluator.py`, which was doing two unrelated jobs. This module
*creates configuration* from a prompt; `evaluator.py` *scores listings*
against it. They share only the AI client.
"""

import logging

from dealcourier.ai.client import single_message
from dealcourier.ai.prompts import get_prompt, render_prompt
from dealcourier.config import get_config, resolve_prompt_model
from dealcourier.db.engine import get_session
from dealcourier.db.models import SearchItem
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


KNOWN_PLATFORMS = ("tutti", "ricardo", "anibis")

# A generated knowledge base is long-form markdown, so this call needs far more
# room -- and far more wall time -- than a per-listing evaluation. It runs once
# per search item, so the cost of the bigger budget is negligible.
SEARCH_ITEM_MAX_TOKENS = 8192
SEARCH_ITEM_TIMEOUT_SECONDS = 300


def generate_search_item_draft(request: str) -> dict | None:
    """Turn a free-text request into a draft search item configuration.

    Returns a dict of SearchItem fields for the user to review in the UI --
    nothing is persisted here. Returns None when the AI call fails.
    """
    prompt = get_prompt("search_item_generation")
    if prompt is None:
        logger.error("search_item_generation prompt not found")
        return None

    user_content = render_prompt(prompt.user_prompt_template, request=request)

    cfg = get_config()
    model = resolve_prompt_model("search_item_generation")
    logger.info(f"Generating search item draft via model={model}: {request[:120]}")

    result = single_message(
        system=prompt.system_prompt,
        user_content=user_content,
        model=model,
        max_tokens=max(cfg.ai_max_tokens, SEARCH_ITEM_MAX_TOKENS),
        timeout=max(cfg.ai_request_timeout_seconds, SEARCH_ITEM_TIMEOUT_SECONDS),
    )

    if result is None:
        logger.warning("Search item generation failed")
        return None

    draft = _normalize_search_item_draft(result, request)
    logger.info(
        f"Generated search item draft '{draft['name']}' with "
        f"{len(draft['custom_filters'] or [])} filters and "
        f"{len(draft['knowledge_base'] or '')} chars of knowledge base"
    )
    return draft


def _clean_str(value) -> str | None:
    """Return a stripped string, or None for empty/missing values."""
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _opt_int(value) -> int | None:
    """Parse an optional int. Returns None rather than a fallback."""
    if value is None:
        return None
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return None


def _opt_float(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def _opt_bool(value, default: bool) -> bool:
    """Parse a flag, falling back to `default` for anything unrecognised.

    Never returns None: these map onto non-nullable columns, so a model that
    answers "yes" instead of true must not blank the field.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1"):
            return True
        if lowered in ("false", "no", "0"):
            return False
    return default


def _normalize_search_item_draft(data: dict, request: str) -> dict:
    """Coerce a raw AI response into the SearchItem field shape.

    Models are inconsistent about types and occasionally invent platforms, so
    every field is clamped to something the create/update endpoints accept.
    """
    platforms = [
        p for p in data.get("platforms", []) or []
        if isinstance(p, str) and p.lower() in KNOWN_PLATFORMS
    ]
    platforms = list(dict.fromkeys(p.lower() for p in platforms)) or ["tutti"]

    filters = [
        f.strip() for f in data.get("custom_filters", []) or []
        if isinstance(f, str) and f.strip()
    ]

    specific_count = _opt_int(data.get("search_terms_specific_count")) or 50
    general_count = _opt_int(data.get("search_terms_general_count")) or 50

    return {
        "name": _clean_str(data.get("name")) or request.strip()[:60] or "New Search Item",
        "platforms": platforms,
        "search_terms_specific_prompt": _clean_str(
            data.get("search_terms_specific_prompt")
        ),
        "search_terms_general_prompt": _clean_str(
            data.get("search_terms_general_prompt")
        ),
        "search_terms_specific_count": max(1, min(specific_count, 200)),
        "search_terms_general_count": max(1, min(general_count, 200)),
        "min_price": _opt_int(data.get("min_price")),
        "max_price": _opt_int(data.get("max_price")),
        "min_profit": _opt_int(data.get("min_profit")),
        "min_value_factor": _opt_float(data.get("min_value_factor")),
        # The prompt asks for these three and the model reasons about them --
        # dropping them here meant a hunt for a 40kg air conditioner was
        # generated with no distance limit at all.
        "max_distance_km": _opt_float(data.get("max_distance_km")),
        "include_auctions": _opt_bool(data.get("include_auctions"), True),
        "include_free": _opt_bool(data.get("include_free"), False),
        "eval_hint": _clean_str(data.get("eval_hint")),
        "knowledge_base": _clean_str(data.get("knowledge_base")),
        "custom_filters": filters or None,
    }
