"""Hunt configuration versions (docs/mcp-analytics-spec.md §5).

Every saved change to a hunt adds a `HuntVersion`: the configuration as it
now is, and what changed against the one before. Evaluations record the
version they were judged under (pipeline._record), `list_hunt_versions`
shows the history and `revert_to` puts a version back exactly.

What is not configuration stays out of the snapshot: the term pool (grown by
the scheduler), the webhook (a credential), and the calibrated threshold and
hidden columns (derived from the rest, and rewritten without a save).
"""

import copy

from sqlalchemy import func, select

from dealcourier.db.models import HuntVersion, SearchItem

FIELDS = ("name", "enabled", "config", "property_criteria", "platforms",
          "search_terms_specific_prompt", "search_terms_general_prompt",
          "search_terms_specific_count", "search_terms_general_count", "min_price", "max_price",
          "min_profit", "min_value_factor", "max_distance_km", "include_auctions", "include_free",
          "eval_hint", "knowledge_base", "custom_filters", "model", "vision_model", "term_decay",
          "term_min_observations")
DERIVED = ("calibration", "hidden_columns", "term_kinds")


def snapshot(hunt) -> dict:
    out = {k: copy.deepcopy(getattr(hunt, k)) for k in FIELDS}
    out["config"] = {k: v for k, v in (out["config"] or {}).items() if k not in DERIVED}
    return out


def diff(old: dict | None, new: dict) -> dict:
    """What changed: field -> [old, new]; config per key; metrics by name."""
    if old is None:
        return {"created": True}
    out = {}
    for key in FIELDS:
        if key == "config":
            continue
        if old.get(key) != new.get(key):
            out[key] = [old.get(key), new.get(key)]
    a, b = old.get("config") or {}, new.get("config") or {}
    for key in sorted(set(a) | set(b)):
        if key == "metrics" or a.get(key) == b.get(key):
            continue
        out[f"config.{key}"] = [a.get(key), b.get(key)]
    ma = {m["name"]: m for m in a.get("metrics") or [] if isinstance(m, dict)}
    mb = {m["name"]: m for m in b.get("metrics") or [] if isinstance(m, dict)}
    metrics = {"added": sorted(set(mb) - set(ma)), "removed": sorted(set(ma) - set(mb)),
               "changed": {n: {k: [ma[n].get(k), mb[n].get(k)] for k in set(ma[n]) | set(mb[n])
                               if ma[n].get(k) != mb[n].get(k)}
                           for n in sorted(set(ma) & set(mb)) if ma[n] != mb[n]}}
    if any(metrics.values()):
        out["metrics"] = metrics
    return out


def latest(session, hunt_id: int) -> HuntVersion | None:
    return session.scalars(select(HuntVersion).where(HuntVersion.hunt_id == hunt_id)
                           .order_by(HuntVersion.id.desc()).limit(1)).first()


def current_id(session, hunt_id: int) -> int | None:
    return session.scalar(select(func.max(HuntVersion.id)).where(HuntVersion.hunt_id == hunt_id))


def record(session, hunt, user_id: int | None = None, note: str | None = None) -> HuntVersion | None:
    """A version for the hunt as it is now, unless nothing changed since the
    last one. Added to the session; the caller commits."""
    from dealcourier.pipeline import config

    now = snapshot(hunt)
    last = latest(session, hunt.id)
    if last is not None and last.snapshot == now:
        return None
    version = HuntVersion(hunt_id=hunt.id, user_id=user_id, snapshot=now, note=note,
                          diff=diff(last.snapshot if last else None, now),
                          pipeline_version=config.version(hunt))
    session.add(version)
    session.flush()
    return version


def history(session, hunt_id: int, limit: int = 50) -> list[dict]:
    rows = session.scalars(select(HuntVersion).where(HuntVersion.hunt_id == hunt_id)
                           .order_by(HuntVersion.id.desc()).limit(limit)).all()
    return [{"version_id": v.id, "at": v.at.isoformat(timespec="seconds"), "user_id": v.user_id,
             "note": v.note, "pipeline_version": v.pipeline_version, "changes": v.diff} for v in rows]


def restore(session, hunt, version_id: int) -> HuntVersion:
    """Put the hunt's configuration back to that version (the caller
    commits, records a new version and recomputes)."""
    version = session.get(HuntVersion, version_id)
    if version is None or version.hunt_id != hunt.id:
        raise LookupError(f"hunt {hunt.id} has no version {version_id}; list_hunt_versions lists them")
    saved = copy.deepcopy(version.snapshot)
    kept = {k: v for k, v in (hunt.config or {}).items() if k in DERIVED}
    for key in FIELDS:
        if key in saved:
            setattr(hunt, key, saved[key] if key != "config" else {**saved["config"], **kept})
    return version


def baseline_all(session) -> int:
    """A first version for every hunt that has none (hunts made before versions)."""
    have = set(session.scalars(select(HuntVersion.hunt_id).distinct()))
    started = 0
    for hunt in session.scalars(select(SearchItem)):
        if hunt.id not in have:
            record(session, hunt, note="baseline")
            started += 1
    session.commit()
    return started
