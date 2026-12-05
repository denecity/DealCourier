"""Hunt CRUD, presets, and drafting a hunt from a description."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select

from dealcourier import geo, users
from dealcourier.ai.generation import draft_hunt, generate_search_terms
from dealcourier.db.engine import get_session
from dealcourier.db.models import SearchItem, SearchTermStat
from dealcourier import pipeline
from dealcourier.pipeline import config as pipeline_config
from dealcourier.db import versions
from dealcourier.pipeline import decide, metrics, presets, validation
from dealcourier.pipeline.config import Criteria
from dealcourier.scheduler import term_scoring
from dealcourier.timeutil import utc_now
from dealcourier.web import generation_jobs
from dealcourier.web.auth import current_user_id

router = APIRouter(tags=["search-items"])


class SearchItemCreate(BaseModel):
    name: str
    enabled: bool = True
    # What the hunt starts from (pipeline/presets); fields not given here
    # take the preset's.
    preset: str = "item"
    property_criteria: dict | None = None
    platforms: list[str] = ["tutti"]
    search_terms_specific_prompt: str | None = None
    search_terms_general_prompt: str | None = None
    search_terms_specific_count: int = 50
    search_terms_general_count: int = 50
    min_price: int | None = None
    max_price: int | None = None
    min_profit: int | None = None
    min_value_factor: float | None = None
    max_distance_km: float | None = None
    include_auctions: bool = True
    include_free: bool = False
    eval_hint: str | None = None
    knowledge_base: str | None = None
    custom_filters: list[str] | None = None
    # Search-term scoring, per hunt. None means "use the shipped default",
    # so a slider the user never touched stays inherited rather than pinned.
    term_decay: float | None = None
    term_min_observations: int | None = None
    # None uses the global models.
    model: str | None = None
    vision_model: str | None = None
    # None keeps the preset's. Markers and ratings are the v3 shape of
    # asked and score metrics; `metrics` (pipeline/metrics) are added to the
    # preset's, replacing those of the same name.
    markers: list[dict] | None = None
    ratings: list[dict] | None = None
    metrics: list[dict] | None = None
    decide: dict | None = None


class SearchItemUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    property_criteria: dict | None = None
    platforms: list[str] | None = None
    search_terms_specific_prompt: str | None = None
    search_terms_general_prompt: str | None = None
    search_terms_specific_count: int | None = None
    search_terms_general_count: int | None = None
    min_price: int | None = None
    max_price: int | None = None
    min_profit: int | None = None
    min_value_factor: float | None = None
    max_distance_km: float | None = None
    include_auctions: bool | None = None
    include_free: bool | None = None
    eval_hint: str | None = None
    knowledge_base: str | None = None
    custom_filters: list[str] | None = None
    # Search-term scoring, per hunt. None means "use the shipped default",
    # so a slider the user never touched stays inherited rather than pinned.
    term_decay: float | None = None
    term_min_observations: int | None = None
    model: str | None = None
    vision_model: str | None = None
    # The hunt's metrics, the whole list (pipeline/metrics). Markers and
    # ratings, the v3 shape, replace its asked and score metrics.
    metrics: list[dict] | None = None
    markers: list[dict] | None = None
    ratings: list[dict] | None = None
    # What a pass takes: {target_per_day, min_rank} (pipeline/decide).
    decide: dict | None = None
    # How the workspace shows it: the columns a row shows, saved views.
    display: list[str] | None = None
    views: list[dict] | None = None
    # Metrics added (replacing those of the same name) or removed by name,
    # the rest kept: a change without sending the whole list back.
    add_metrics: list[dict] | None = None
    remove_metrics: list[str] | None = None
    # A HuntVersion id (db/versions): the configuration put back as it was.
    revert_to: int | None = None


@router.get("/search-items")
def list_search_items(user_id: int = Depends(current_user_id)):
    session = get_session()
    try:
        items = session.execute(
            select(SearchItem).where(SearchItem.id.in_(users.hunt_ids(user_id))).order_by(SearchItem.id)
        ).scalars().all()
        return [_item_to_dict(item) for item in items]
    finally:
        session.close()


@router.get("/search-items/presets")
def list_presets():
    return presets.listing()


def _normalise_property(session, user_id: int, generators: list[str], platforms: list[str],
                        criteria: dict | None):
    """Clean criteria through the same parser the scheduler uses, so what is
    stored is exactly what will run, and keep a hunt's platforms to the ones
    that can answer its generators. Anchors are stored as references to the
    owner's places."""
    allowed = presets.sources(generators)
    platforms = [p for p in platforms if p in allowed] or allowed[:1]
    if criteria is None:
        return platforms, None
    criteria = Criteria.from_dict(criteria).to_dict()
    criteria["anchors"] = users.anchor_refs(session, user_id, criteria["anchors"])
    return platforms, criteria


@router.post("/search-items")
def create_search_item(data: SearchItemCreate, user_id: int = Depends(current_user_id),
                       validate_only: bool = False):
    """A new hunt; `validate_only` checks it and returns what would be
    saved, with warnings, and saves nothing."""
    session = get_session()
    try:
        name, preset = presets.preset(data.preset)
        values = data.model_dump() | {k: v for k, v in preset["fields"].items()
                                      if k not in data.model_fields_set}
        given = {k: values.pop(k) for k in ("preset", "markers", "ratings", "decide", "metrics")}
        config = {**preset["config"], "preset": name,
                  **{k: v for k, v in given.items() if k not in ("preset", "metrics") and v is not None}}
        if data.custom_filters and "markers" not in data.model_fields_set:
            config["markers"] = presets.filter_markers(config["markers"], data.custom_filters,
                                                       "photo_markers" in config["components"])
        platforms, criteria = _normalise_property(
            session, user_id, config["generators"], values.pop("platforms"), values.pop("property_criteria"))
        home = users.home_place(user_id)
        if "areas" in config["generators"] and criteria is not None and not criteria["areas"] and home:
            # A home hunt without an area searches nothing. Start around the
            # user's home; the editor opens straight onto it.
            place = geo.nearest_postcode(home.lat, home.lon, home.country)
            criteria["areas"] = [{
                "label": place[1] if place and place[1] else "Home",
                "lat": home.lat, "lon": home.lon, "radius_km": 4.0, "realadvisor_slug": None,
            }]
        item = SearchItem(
            **values | {"model": values["model"] or None, "vision_model": values["vision_model"] or None},
            owner_id=user_id, config=config, property_criteria=criteria, platforms=platforms,
            created_at=utc_now(), updated_at=utc_now(),
        )
        # What the preset, the markers, ratings and thresholds amount to, then
        # the metrics given, by name.
        found = metrics.validate(metrics.from_legacy(item), strict=False)
        preset_metrics = found
        if given["metrics"] is not None:
            extra = {m["name"]: m for m in metrics.validate(given["metrics"])}
            found = [extra.pop(m["name"], m) for m in found] + list(extra.values())
        item.config = {**{k: v for k, v in config.items() if k not in ("markers", "ratings")},
                       "metrics": metrics.validate(found)}
        if criteria is not None:
            item.property_criteria = {k: v for k, v in criteria.items() if k not in metrics.CRITERIA}
        # What the preset made is not the caller's to fix; what they gave is.
        warnings = validation.check(metrics.of(item), validation.Scope.of(item, session), preset_metrics)
        if validate_only:
            return {"valid": True, "config": _item_to_dict(item), "warnings": warnings}
        session.add(item)
        session.commit()
        versions.record(session, item, user_id, "created")
        session.commit()
        session.refresh(item)
        return {**_item_to_dict(item), "warnings": warnings}
    except Exception as e:
        session.rollback()
        return {"error": str(e)}
    finally:
        session.close()



@router.get("/search-items/{item_id}/terms")
def search_item_terms(item_id: int, user_id: int = Depends(current_user_id)):
    """Per-term effectiveness for one search item, grouped by platform.

    Exists because the sampler silently decides not to query things. Without a
    way to see the scores, "why did it stop finding X" would be unanswerable.
    """
    session = get_session()
    try:
        item = users.own_hunt(session, user_id, item_id)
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


def _create_from_draft(draft: dict, user_id: int) -> dict:
    """Persist a generated draft as a real hunt.

    Routed through SearchItemCreate so a generated hunt is validated and
    defaulted exactly like a hand-made one -- and so a field the generator
    starts emitting is rejected loudly here rather than silently dropped.
    """
    return create_search_item(SearchItemCreate(**draft), user_id=user_id)


@router.post("/search-items/generate")
def generate_search_item(data: SearchItemGenerate, user_id: int = Depends(current_user_id)):
    """Start drafting a hunt from a free-text request.

    Returns immediately with a job to poll; see `generation_jobs` for why this
    cannot be a synchronous call. The hunt is created by the job itself, so a
    closed tab no longer loses two minutes of work.
    """
    request = (data.prompt or "").strip()
    if not request:
        return {"error": "Prompt is empty"}

    return generation_jobs.start(
        request, persist=lambda draft: _create_from_draft(draft, user_id),
        draft=lambda text: draft_hunt(text, user_id), owner_id=user_id,
    )


@router.get("/search-items/generate")
def list_generation_jobs(user_id: int = Depends(current_user_id)):
    """In-flight and recently finished drafts, so a reload restores the row."""
    return {"jobs": generation_jobs.all_jobs(user_id)}


@router.delete("/search-items/generate/{job_id}")
def dismiss_generation_job(job_id: str, user_id: int = Depends(current_user_id)):
    return {"dismissed": generation_jobs.dismiss(job_id, user_id)}


@router.put("/search-items/{item_id}")
def update_search_item(item_id: int, data: SearchItemUpdate,
                       user_id: int = Depends(current_user_id), validate_only: bool = False):
    """Change a hunt. Every saved change adds a version (db/versions);
    `validate_only` runs every check and returns what would be saved, with
    warnings, and changes nothing."""
    session = get_session()
    try:
        item = users.own_hunt(session, user_id, item_id)
        if item is None:
            return {"error": "Not found"}
        try:
            state = apply_update(session, item, data, user_id)
        except (metrics.MetricError, LookupError) as e:
            session.rollback()
            return {"error": str(e)}
        warnings = state["warnings"] + _history_warnings(session, item, state)
        if validate_only:
            out = {"valid": True, "config": _item_to_dict(item), "warnings": warnings,
                   "version_id": versions.current_id(session, item.id)}
            session.rollback()
            return out
        session.commit()
        version = versions.record(session, item, user_id,
                                  f"revert to {data.revert_to}" if data.revert_to else None)
        session.commit()
        if state["decide"]:
            decide.calibrate(session, item)
        if state["recompute"]:
            metrics.recompute(session, item)
        session.refresh(item)
        return {**_item_to_dict(item), "warnings": warnings,
                "version_created": version.id if version is not None else None}
    except Exception as e:
        session.rollback()
        return {"error": str(e)}
    finally:
        session.close()


def apply_update(session, item: SearchItem, data: SearchItemUpdate, user_id: int) -> dict:
    """Apply an update to the hunt in the session, without committing: what
    a save, a validate_only and a simulation share. MetricError or
    LookupError says what is wrong with it."""
    changes = data.model_dump(exclude_unset=True)
    before = metrics.of(item)
    if changes.pop("revert_to", None) is not None:
        versions.restore(session, item, data.revert_to)
        return {"before": before, "found": metrics.of(item), "recompute": True,
                "decide": True, "warnings": []}
    found = _metrics_changes(item, before, changes)
    if "platforms" in changes or "property_criteria" in changes:
        changes["platforms"], changes["property_criteria"] = _normalise_property(
            session, user_id, pipeline_config.generators(item),
            changes.get("platforms", item.platforms or []),
            changes.get("property_criteria", item.property_criteria),
        )
    config = dict(item.config or {})
    if changes.get("property_criteria") is not None:
        changes["property_criteria"] = {k: v for k, v in changes["property_criteria"].items()
                                        if k not in metrics.CRITERIA}
    recompute = found != before or "metrics" not in config
    if recompute:
        for key in ("markers", "ratings"):
            config.pop(key, None)
        config["metrics"] = found
        # A metric that goes takes its column out of sight, one that
        # comes back brings it back.
        gone = {metrics.column(m) for m in before} - {metrics.column(m) for m in found} - {None}
        config["hidden_columns"] = sorted((set(config.get("hidden_columns") or []) | gone)
                                          - {metrics.column(m) for m in found})
    for key in ("decide", "display", "views"):
        if key in changes:
            config.pop(key, None)
            if changes[key] is not None:
                config[key] = changes[key]
            changes.pop(key)
    item.config = config
    for field, value in changes.items():
        setattr(item, field, value)
    item.updated_at = utc_now()
    # Anchors and components may have changed with the criteria: checked last.
    warnings = validation.check(metrics.of(item), validation.Scope.of(item, session), before)
    return {"before": before, "found": found, "recompute": recompute,
            "decide": "decide" in data.model_fields_set, "warnings": warnings}


def _history_warnings(session, item, state) -> list[str]:
    """What the hunt's own recent evaluations say about its metrics."""
    from dealcourier import analytics

    try:
        return analytics.history_warnings(session, item, state["found"])
    except Exception:   # advice, never a reason to refuse a save
        return []


@router.delete("/search-items/{item_id}")
def delete_search_item(item_id: int, user_id: int = Depends(current_user_id)):
    session = get_session()
    try:
        item = users.own_hunt(session, user_id, item_id)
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


@router.get("/search-items/{item_id}/calibration")
def calibration(item_id: int, target: float | None = None, days: int = 7,
                user_id: int = Depends(current_user_id)):
    """What a target of passes per day would do, replayed over the last days
    of stored ranks; the hunt's own target when none is given."""
    session = get_session()
    try:
        item = users.own_hunt(session, user_id, item_id)
        if item is None:
            return {"error": "Not found"}
        target = target or pipeline_config.passing(item)["target_per_day"]
        if not target or target <= 0:
            return {"error": "No target"}
        return decide.preview(session, item, target, min(max(days, 1), 90))
    finally:
        session.close()


@router.post("/search-items/{item_id}/rejudge")
def rejudge(item_id: int, user_id: int = Depends(current_user_id)):
    """Judge every listing of the hunt again under its current settings;
    earlier judgements stay, and nothing is alerted again."""
    session = get_session()
    try:
        if users.own_hunt(session, user_id, item_id) is None:
            return {"error": "Not found"}
        pairs = decide.rejudge_all(session, item_id)
    finally:
        session.close()
    pipeline.submit(pairs)
    return {"status": "queued", "count": len(pairs)}


@router.post("/search-items/{item_id}/regenerate-terms")
def regenerate_terms(item_id: int, user_id: int = Depends(current_user_id)):
    session = get_session()
    try:
        item = users.own_hunt(session, user_id, item_id)
        if item is None:
            return {"error": "Not found"}
        terms = generate_search_terms(item)
        return {"terms": terms, "count": len(terms)}
    finally:
        session.close()


def _metrics_changes(item: SearchItem, before: list[dict], changes: dict) -> list[dict]:
    """The hunt's metrics after an update: the list given whole, then
    markers and ratings in their v3 shape, then the v3 threshold fields and
    any place-criteria bound that differs from what the metrics say."""
    found = metrics.validate(changes.pop("metrics") or []) if "metrics" in changes else before
    if changes.get("add_metrics") or changes.get("remove_metrics"):
        added = {m["name"]: m for m in metrics.validate(changes.get("add_metrics") or [])}
        removed = set(changes.get("remove_metrics") or [])
        unknown = removed - {m["name"] for m in found}
        if unknown:
            raise metrics.MetricError(f"remove_metrics: no metric named {', '.join(sorted(unknown))}; "
                                      f"the hunt has {', '.join(m['name'] for m in found)}")
        found = [added.pop(m["name"], m) for m in found if m["name"] not in removed] + list(added.values())
    changes.pop("add_metrics", None)
    changes.pop("remove_metrics", None)
    if "markers" in changes:
        found = metrics.replace_asked(found, changes.pop("markers") or [])
    if "ratings" in changes:
        found = metrics.replace_scores(found, changes.pop("ratings") or [])
    legacy = {k: changes[k] for k in metrics.FIELDS if k in changes}
    now = metrics.criteria_view(found)
    legacy |= {k: v for k, v in (changes.get("property_criteria") or {}).items()
               if k in metrics.CRITERIA and v != now[k]}
    if legacy:
        found = metrics.apply_fields(found, legacy, "photo_markers" in pipeline_config.components(item))
    return metrics.validate(found) if found is not before else before


def _version_of(item: SearchItem) -> int | None:
    from sqlalchemy.orm import object_session

    session = object_session(item)
    return versions.current_id(session, item.id) if session is not None and item.id else None


def _item_to_dict(item: SearchItem) -> dict:
    # Both the stored value (None = inherited) and what the sampler will
    # actually use, so a slider can render the effective number while still
    # knowing the user never pinned it.
    effective = term_scoring.tuning(item)
    found = metrics.of(item)
    return {
        "term_tuning": {
            "term_decay": item.term_decay,
            "term_min_observations": item.term_min_observations,
        },
        "term_tuning_effective": {
            "term_decay": effective.decay,
            "term_min_observations": effective.min_observations,
        },
        "id": item.id,
        "name": item.name,
        "enabled": item.enabled,
        "preset": (item.config or {}).get("preset"),
        "generators": pipeline_config.generators(item),
        # Parsed, so anchors arrive with their place's label and coordinates;
        # its bounds are the metrics'.
        "property_criteria": ({**Criteria.from_dict(item.property_criteria).to_dict(),
                               **metrics.criteria_view(found)}
                              if item.property_criteria is not None else None),
        "platforms": item.platforms,
        "sources_allowed": presets.sources(pipeline_config.generators(item)),
        "search_terms_specific_prompt": item.search_terms_specific_prompt,
        "search_terms_general_prompt": item.search_terms_general_prompt,
        "search_terms_specific_count": item.search_terms_specific_count,
        "search_terms_general_count": item.search_terms_general_count,
        "cached_search_terms": item.cached_search_terms,
        "terms_generated_at": item.terms_generated_at.isoformat() if item.terms_generated_at else None,
        # The v3 thresholds, as the metrics say them.
        **metrics.legacy_view(found),
        "eval_hint": item.eval_hint,
        "knowledge_base": item.knowledge_base,
        "model": item.model,
        "vision_model": item.vision_model,
        "metrics": found,
        "markers": pipeline_config.markers(item),
        "ratings": pipeline_config.ratings(item),
        "weights": pipeline_config.weights(item),
        "decide": pipeline_config.passing(item),
        "threshold": decide.threshold(item),
        "calibration": (item.config or {}).get("calibration"),
        "version_id": _version_of(item),
        "display": (item.config or {}).get("display"),
        "views": (item.config or {}).get("views") or [],
        "components": pipeline_config.components(item),
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }
