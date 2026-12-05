"""The verdict: rank, the pass threshold and how rare a find is (v3 §7, D8, D11).

A listing's rank is the weighted mean of its ratings (`overall` is one
criterion like the others). It passes when the decide gates hold and its rank
reaches the hunt's threshold: fixed (`min_rank`), or, with a target number of
passes per day, calibrated to the rank that would have given that many over
the last 90 days. Calibration reads only stored ranks (no AI calls), runs
daily and when the target changes, and can be previewed as a replay of the
last week. Percentile and rarity place a listing in the same window.
"""

from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, text

from dealcourier.db import hunts
from dealcourier.pipeline import config
from dealcourier.pipeline.rules import Rules, reject
from dealcourier.timeutil import utc_now

WINDOW_DAYS = 90
MIN_CALIBRATION = 10   # ranked listings before the calibrated threshold replaces min_rank
MIN_STATISTICS = 30    # before percentile and rarity mean anything


class Decide(Rules):
    """The `thresholds` gates (size, value factor, profit), then the rank."""

    produces = {**Rules.produces, "rank": "float", "percentile": "float", "rarity_days": "float"}

    def __init__(self):
        super().__init__("decide", {"rating_overall"}, "failed")

    def run(self, item, ctx):
        item.rank = rank(item, config.weights(ctx.hunt))
        if item.rank is not None:
            ranks, days = window(ctx.session, ctx.hunt.id, exclude=item.id)
            if len(ranks) >= MIN_STATISTICS:
                item.percentile = round(100 * sum(r <= item.rank for r in ranks) / len(ranks), 1)
                item.rarity_days = round(days / (1 + sum(r >= item.rank for r in ranks)), 1)
        super().run(item, ctx)
        bar = threshold(ctx.hunt)
        if item.state == "new":
            # An unrated listing passes: a missing answer is not a no.
            if item.rank is not None and bar is not None and item.rank < bar:
                reject(item, f"rank {item.rank:g} below {bar:g}", self.state, self.name)
            else:
                item.state = "passed"
        return item


def rank(item, weights: dict[str, float]) -> float | None:
    """Σ wᵢ·ratingᵢ / Σ wᵢ over the ratings the judge gave."""
    given = {n: getattr(item, f"rating_{n}") for n in weights}
    total = sum(w for n, w in weights.items() if given[n] is not None)
    if not total:
        return None
    return round(sum(w * given[n] for n, w in weights.items() if given[n] is not None) / total, 1)


def threshold(hunt) -> float | None:
    """The rank a listing needs: calibrated when the hunt has a target and
    enough history, else its fixed minimum."""
    target = config.passing(hunt)
    calibrated = (hunt.config or {}).get("calibration") or {}
    if target["target_per_day"] and calibrated.get("threshold") is not None:
        return calibrated["threshold"]
    return target["min_rank"]


# ─── The window and the calibrator ─────────────────────────────────

def window(session, hunt_id: int, now: datetime | None = None, exclude: int | None = None):
    """Ranks of the listings matched in the last 90 days that the rank alone
    decided (passed, or failed on it), and the days the window covers: the
    hunt's age when it is younger, so a new hunt is not diluted. A hunt's
    first day is left out: its first sweep finds what is already on the
    market, many days' worth, not one day's new listings."""
    rows, days = _ranked(session, hunt_id, now)
    return [r for i, _, r in rows if i != exclude], days


def _ranked(session, hunt_id: int, now: datetime | None = None):
    now = now or utc_now()
    t = hunts.table(session.connection(), hunt_id)
    first = session.scalar(select(func.min(t.c.matched_at)))
    since = max(now - timedelta(days=WINDOW_DAYS), (first or now) + timedelta(days=1))
    days = max(1.0, (now - since).total_seconds() / 86400)
    rows = session.execute(select(t.c.listing_id, t.c.matched_at, t.c.rank).where(
        t.c.rank.is_not(None), t.c.state.in_(("passed", "failed")),
        t.c.matched_at >= since, t.c.matched_at < now,
        or_(t.c.reject_reason.is_(None), t.c.reject_reason.like("rank %")))).all()
    return rows, days


def calibrated(ranks: list[float], days: float, target: float) -> float | None:
    """The rank that `target` passes a day would have needed: halfway between
    the last that passes and the first that does not."""
    if len(ranks) < MIN_CALIBRATION:
        return None
    ranks = sorted(ranks, reverse=True)
    k = max(1, round(target * days))
    if k >= len(ranks):
        return ranks[-1]
    return round((ranks[k - 1] + ranks[k]) / 2, 2)


def calibrate(session, hunt) -> dict | None:
    """Recompute and store the hunt's calibrated threshold; None without a target."""
    target = config.passing(hunt)["target_per_day"]
    stored = dict(hunt.config or {})
    # The labels' suggestion (analytics.suggest_threshold) outlives the target.
    suggested = (stored.get("calibration") or {}).get("suggested")
    keep = {"suggested": suggested} if suggested else {}
    if not target:
        if stored.get("calibration") is not None and stored["calibration"] != (keep or None):
            stored["calibration"] = keep or None
            if not keep:
                stored.pop("calibration")
            hunt.config = stored
            session.commit()
        return None
    ranks, days = window(session, hunt.id)
    stored["calibration"] = {"threshold": calibrated(ranks, days, target), "target_per_day": target,
                             "ranked": len(ranks), "days": round(days, 1),
                             "at": utc_now().isoformat(timespec="seconds"), **keep}
    hunt.config = stored
    session.commit()
    return stored["calibration"]


def calibrate_all(session) -> int:
    from dealcourier.db.models import SearchItem

    found = [h for h in session.scalars(select(SearchItem)) if config.passing(h)["target_per_day"]]
    for hunt in found:
        calibrate(session, hunt)
    return len(found)


def preview(session, hunt, target: float, days: int = 7, now: datetime | None = None) -> dict:
    """What a target would do: the threshold it gives now, and a replay of
    the last `days` days, each day judged with the threshold calibrated on
    everything before it."""
    now = now or utc_now()
    ranks, span = window(session, hunt.id, now)
    out = {"target_per_day": target, "threshold": calibrated(ranks, span, target),
           "ranked": len(ranks), "days": []}
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    for back in range(days, 0, -1):
        start = today - timedelta(days=back)
        before, before_days = window(session, hunt.id, start)
        bar = calibrated(before, before_days, target)
        that_day = [r for _, at, r in _ranked(session, hunt.id, start + timedelta(days=1))[0]
                    if at >= start]
        out["days"].append({"day": start.date().isoformat(), "threshold": bar, "ranked": len(that_day),
                            "passes": None if bar is None else sum(r >= bar for r in that_day)})
    replayed = [d["passes"] for d in out["days"] if d["passes"] is not None]
    out["mean_passes"] = round(sum(replayed) / len(replayed), 2) if replayed else None
    return out


# ─── Re-judge all ──────────────────────────────────────────────────

def rejudge_all(session, hunt_id: int, listing_ids=None) -> list[tuple[int, int]]:
    """Every judged listing of the hunt back to new, for the pipeline to
    judge again under today's settings (D10). Earlier judgements stay; the
    location report is kept but its trips go, as the places may have moved.
    They are not alerted again. Returns the (hunt, listing) pairs to queue.
    `listing_ids` narrows it to those listings (Re-judge on one listing)."""
    from dealcourier import pipeline

    t = hunts.table(session.connection(), hunt_id)
    ids = list(session.scalars(select(t.c.listing_id).where(
        t.c.state != "new", *([t.c.listing_id.in_(listing_ids)] if listing_ids is not None else []))))
    if ids:
        cleared = "".join(f", {c} = NULL" for c in ("eval_reasoning", "distance_km") if c in t.c)
        trips = ", geo_report = json_remove(geo_report, '$.commutes')" if "geo_report" in t.c else ""
        session.execute(text(
            f"UPDATE {hunts.name(hunt_id)} SET state = 'new', reject_reason = NULL, rejected_by = NULL"
            f"{cleared}{trips} WHERE listing_id IN ({','.join(str(int(i)) for i in ids)})"))
    session.commit()
    pipeline.quiet.update((hunt_id, i) for i in ids)
    return [(hunt_id, i) for i in ids]
