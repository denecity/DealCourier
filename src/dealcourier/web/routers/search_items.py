"""Search item CRUD and the AI search-item generator."""

from fastapi import APIRouter
from pydantic import BaseModel
from sqlalchemy import select

from dealcourier.ai.generation import generate_search_item_draft, generate_search_terms
from dealcourier.db.engine import get_session
from dealcourier.db.models import SearchItem, SearchTermStat
from dealcourier.scheduler import term_scoring
from dealcourier.timeutil import utc_now

router = APIRouter(tags=["search-items"])


class SearchItemCreate(BaseModel):
    name: str
    enabled: bool = True
    platforms: list[str] = ["tutti"]
    search_terms_specific_prompt: str | None = None
    search_terms_general_prompt: str | None = None
    search_terms_specific_count: int = 50
    search_terms_general_count: int = 50
    min_price: int | None = None
    max_price: int | None = None
    min_profit: int | None = None
    min_value_factor: float | None = None
    include_auctions: bool = True
    include_free: bool = False
    eval_hint: str | None = None
    knowledge_base: str | None = None
    custom_filters: list[str] | None = None


class SearchItemUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    platforms: list[str] | None = None
    search_terms_specific_prompt: str | None = None
    search_terms_general_prompt: str | None = None
    search_terms_specific_count: int | None = None
    search_terms_general_count: int | None = None
    min_price: int | None = None
    max_price: int | None = None
    min_profit: int | None = None
    min_value_factor: float | None = None
    include_auctions: bool | None = None
    include_free: bool | None = None
    eval_hint: str | None = None
    knowledge_base: str | None = None
    custom_filters: list[str] | None = None


@router.get("/search-items")
def list_search_items():
    session = get_session()
    try:
        items = session.execute(
            select(SearchItem).order_by(SearchItem.id)
        ).scalars().all()
        return [_item_to_dict(item) for item in items]
    finally:
        session.close()


@router.post("/search-items")
def create_search_item(data: SearchItemCreate):
    session = get_session()
    try:
        item = SearchItem(
            name=data.name,
            enabled=data.enabled,
            platforms=data.platforms,
            search_terms_specific_prompt=data.search_terms_specific_prompt,
            search_terms_general_prompt=data.search_terms_general_prompt,
            search_terms_specific_count=data.search_terms_specific_count,
            search_terms_general_count=data.search_terms_general_count,
            min_price=data.min_price,
            max_price=data.max_price,
            min_profit=data.min_profit,
            min_value_factor=data.min_value_factor,
            include_auctions=data.include_auctions,
            include_free=data.include_free,
            eval_hint=data.eval_hint,
            knowledge_base=data.knowledge_base,
            custom_filters=data.custom_filters,
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        session.add(item)
        session.commit()
        session.refresh(item)
        return _item_to_dict(item)
    except Exception as e:
        session.rollback()
        return {"error": str(e)}
    finally:
        session.close()


class WebhookUpdate(BaseModel):
    # Write-only, like the global one. Empty string clears the override.
    webhook_url: str


@router.get("/search-items/webhooks")
def list_item_webhooks():
    """Which hunts route their alerts to their own channel.

    Never returns the URLs themselves — a webhook is a bearer credential, and
    the dashboard may be reachable on the LAN. Only whether one is set.
    """
    session = get_session()
    try:
        items = session.execute(
            select(SearchItem).order_by(SearchItem.id)
        ).scalars().all()
        return [
            {
                "id": i.id,
                "name": i.name,
                "has_override": bool((i.discord_webhook_url or "").strip()),
            }
            for i in items
        ]
    finally:
        session.close()


@router.put("/search-items/{item_id}/webhook")
def set_item_webhook(item_id: int, data: WebhookUpdate):
    session = get_session()
    try:
        item = session.get(SearchItem, item_id)
        if item is None:
            return {"error": "Not found"}

        url = (data.webhook_url or "").strip()
        if url and not url.startswith("https://"):
            return {"error": "Webhook URL must start with https://"}

        # Empty clears the override, which is the only way back to the global
        # webhook once one has been set.
        item.discord_webhook_url = url or None
        item.updated_at = utc_now()
        session.commit()
        return {"id": item.id, "has_override": bool(url)}
    except Exception as e:
        session.rollback()
        return {"error": str(e)}
    finally:
        session.close()


@router.get("/search-items/{item_id}/terms")
def search_item_terms(item_id: int):
    """Per-term effectiveness for one search item, grouped by platform.

    Exists because the sampler silently decides not to query things. Without a
    way to see the scores, "why did it stop finding X" would be unanswerable.
    """
    session = get_session()
    try:
        item = session.get(SearchItem, item_id)
        if item is None:
            return {"error": "Not found"}

        pool = item.cached_search_terms or []
        rows = session.execute(
            select(SearchTermStat)
            .where(SearchTermStat.search_item_id == item_id)
            .order_by(SearchTermStat.platform, SearchTermStat.term)
        ).scalars().all()

        platforms: dict[str, list[dict]] = {}
        for row in rows:
            platforms.setdefault(row.platform, []).append({
                "term": row.term,
                "score": round(term_scoring.score(row), 3),
                "proven": (row.observations or 0) >= term_scoring.MIN_OBSERVATIONS,
                "observations": row.observations or 0,
                "commits": row.total_commits or 0,
                "relevant": row.total_relevant or 0,
                "evaluated": row.total_evaluated or 0,
                "seconds_per_query": (
                    round(row.avg_query_seconds, 2) if row.avg_query_seconds else None
                ),
                "last_used_at": (
                    row.last_used_at.isoformat() if row.last_used_at else None
                ),
            })

        # Highest expected yield first: that's the order the sampler favours.
        for terms in platforms.values():
            terms.sort(key=lambda t: (-t["score"], t["term"]))

        scored = {(r.platform, r.term) for r in rows}
        return {
            "pool_size": len(pool),
            "platforms": platforms,
            # Terms in the pool that no platform has queried yet.
            "unqueried": sorted(
                t for t in pool
                if not any((p, t) in scored for p in platforms)
            ),
        }
    finally:
        session.close()


class SearchItemGenerate(BaseModel):
    prompt: str


@router.post("/search-items/generate")
def generate_search_item(data: SearchItemGenerate):
    """Draft a full search item config from a free-text request.

    Returns the proposed fields for review in the UI. Nothing is persisted --
    the user edits the prefilled form and saves it like any other item.
    """
    request = (data.prompt or "").strip()
    if not request:
        return {"error": "Prompt is empty"}

    try:
        draft = generate_search_item_draft(request)
    except Exception as e:
        return {"error": str(e)}

    if draft is None:
        return {"error": "AI generation failed. Check the logs and your API key."}
    return {"draft": draft}


@router.put("/search-items/{item_id}")
def update_search_item(item_id: int, data: SearchItemUpdate):
    session = get_session()
    try:
        item = session.get(SearchItem, item_id)
        if item is None:
            return {"error": "Not found"}

        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(item, field, value)
        item.updated_at = utc_now()

        session.commit()
        session.refresh(item)
        return _item_to_dict(item)
    except Exception as e:
        session.rollback()
        return {"error": str(e)}
    finally:
        session.close()


@router.delete("/search-items/{item_id}")
def delete_search_item(item_id: int):
    session = get_session()
    try:
        item = session.get(SearchItem, item_id)
        if item is None:
            return {"error": "Not found"}
        session.delete(item)
        session.commit()
        return {"status": "deleted"}
    except Exception as e:
        session.rollback()
        return {"error": str(e)}
    finally:
        session.close()


@router.post("/search-items/{item_id}/regenerate-terms")
def regenerate_terms(item_id: int):
    session = get_session()
    try:
        item = session.get(SearchItem, item_id)
        if item is None:
            return {"error": "Not found"}
        terms = generate_search_terms(item)
        return {"terms": terms, "count": len(terms)}
    finally:
        session.close()


def _item_to_dict(item: SearchItem) -> dict:
    return {
        "id": item.id,
        "name": item.name,
        "enabled": item.enabled,
        "platforms": item.platforms,
        "search_terms_specific_prompt": item.search_terms_specific_prompt,
        "search_terms_general_prompt": item.search_terms_general_prompt,
        "search_terms_specific_count": item.search_terms_specific_count,
        "search_terms_general_count": item.search_terms_general_count,
        "cached_search_terms": item.cached_search_terms,
        "terms_generated_at": item.terms_generated_at.isoformat() if item.terms_generated_at else None,
        "min_price": item.min_price,
        "max_price": item.max_price,
        "min_profit": item.min_profit,
        "min_value_factor": item.min_value_factor,
        "include_auctions": bool(item.include_auctions),
        "include_free": bool(item.include_free),
        "eval_hint": item.eval_hint,
        "knowledge_base": item.knowledge_base,
        "custom_filters": item.custom_filters,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }
