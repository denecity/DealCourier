"""The pipeline: what happens to a listing once a hunt has matched it.

A hunt's pipeline is a list of components (pipeline/config.components). Each
reads columns and listing fields, writes columns of the hunt's own table
(added when a hunt first needs them, D7), and may decide the listing's
`state`. They run in dependency order, cheapest first, so a flat that is too
expensive never costs a lookup and one on a motorway never costs a token.
Once the state is decided only `final` components (alerts) still run, and
every decision is kept as a `judgements` row (D6).

The worker pool (v3 §6) runs a listing in two phases: everything before the
first AI component, then the rest. Hunts take turns within a phase, and every
queued cheap phase runs before any AI phase, so a burst of new listings is
gated in seconds and only what survives waits for the model.
"""

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime

from dealcourier import users
from dealcourier.db import hunts
from dealcourier.db.engine import get_session
from dealcourier.db.models import Judgement, SearchItem

logger = logging.getLogger("dealcourier.pipeline")

COSTS = ("free", "api", "ai", "vision")


class Component:
    name: str = ""
    requires: set[str] = set()          # columns / listing fields read
    produces: dict[str, str] = {}       # hunt columns written, name -> db.hunts type
    cost: str = "free"
    final = False                       # still runs once the state is decided

    def columns(self, ctx) -> dict[str, str]:
        return self.produces

    def run(self, item, ctx):
        """Returns the item, or None when it cannot answer now (the model is
        unreachable): the listing then stays new and nothing is recorded."""
        return item


@dataclass
class HuntContext:
    hunt: SearchItem
    criteria: object                    # config.Criteria, for hunts with places
    home: tuple[float, float] | None
    session: object
    steps: list[Component]
    markers: list[dict]                 # config.markers
    ratings: list[dict]                 # config.ratings
    model: str
    vision_model: str
    metrics: list[dict] | None = None   # pipeline/metrics.of
    env: object = None                  # pipeline/metrics.Env, what formulas read besides the listing


def order(steps: list[Component]) -> list[Component]:
    """Producers before their readers, then the cheapest; ties keep the
    configured order."""
    out: list[Component] = []
    while len(out) < len(steps):
        ready = [s for s in steps if s not in out and all(
            p in out or p is s for key in s.requires for p in steps if key in p.produces)]
        if not ready:
            raise ValueError(f"circular requirements: {[s.name for s in steps if s not in out]}")
        out.append(min(ready, key=lambda s: COSTS.index(s.cost)))
    return out


_columns_lock = threading.Lock()
# (hunt, listing) pairs being judged again (decide.rejudge_all): decided and
# recorded as usual, but not alerted, or a re-judge would replay months of passes.
quiet: set[tuple[int, int]] = set()


def context(session, hunt_id: int) -> HuntContext:
    from dealcourier.pipeline import config, metrics

    hunt = session.get(SearchItem, hunt_id)
    criteria = config.Criteria.from_item(hunt) if hunt.property_criteria else None
    ctx = HuntContext(hunt, criteria, users.home(hunt.owner_id, session), session,
                      order([REGISTRY[name] for name in config.components(hunt)]),
                      config.markers(hunt), config.ratings(hunt), *config.models(hunt),
                      metrics=metrics.of(hunt), env=metrics.Env(criteria, metrics.of(hunt)))
    wanted = {c: k for s in ctx.steps for c, k in s.columns(ctx).items()}
    if any(c not in hunts.table(session.connection(), hunt_id).c for c in wanted):
        with _columns_lock:
            for column, kind in wanted.items():
                hunts.add_column(session.connection(), hunt_id, column, kind)
            session.commit()
    return ctx


def run(hunt_id: int, listing_id: int, phase: int = 0, ms: int = 0) -> int | None:
    """One phase of one listing's pipeline. Returns the milliseconds spent so
    far when the AI phase is still to run, else None."""
    session = get_session()
    try:
        item = hunts.load(session, hunt_id, listing_id)
        if item is None or item.state != "new":
            return None
        ctx = context(session, hunt_id)
        for step in ctx.steps:   # columns context() may just have added
            for column in step.columns(ctx):
                item._row.setdefault(column, None)
        split = next((i for i, s in enumerate(ctx.steps) if s.cost in ("ai", "vision")),
                     len(ctx.steps))
        started, ran = time.monotonic(), []
        for index in range(split if phase else 0, len(ctx.steps)):
            step = ctx.steps[index]
            if item.state == "new" and index == split and phase == 0:
                return ms + int((time.monotonic() - started) * 1000)
            if item.state != "new" and not step.final:
                continue
            answered = step.run(item, ctx) is not None
            item.commit()   # no write stays open across the next step's network calls
            if not answered:
                return None
            ran.append(step)
        if item.state != "new":
            _record(ctx, item, ran, ms + int((time.monotonic() - started) * 1000))
            quiet.discard((hunt_id, listing_id))
        return None
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _record(ctx: HuntContext, item, ran: list[Component], ms: int) -> None:
    from dealcourier.db import versions
    from dealcourier.pipeline import config

    def plain(value):
        return value.isoformat() if isinstance(value, datetime) else value

    item.pipeline_version = config.version(ctx.hunt)
    judged = any(s.cost in ("ai", "vision") for s in ran)
    ctx.session.add(Judgement(
        hunt_id=ctx.hunt.id, listing_id=item.id, pipeline_version=item.pipeline_version,
        model=ctx.model if judged else None, duration_ms=ms,
        config_version=versions.current_id(ctx.session, ctx.hunt.id),
        outputs={c: plain(item._row[c]) for s in ctx.steps for c in s.columns(ctx) if c in item._row}))
    item.commit()


def run_now(hunt_id: int, listing_id: int) -> None:
    """Both phases, in this thread."""
    ms = run(hunt_id, listing_id)
    if ms is not None:
        run(hunt_id, listing_id, 1, ms)


# ─── Worker pool ─────────────────────────────────────────────────────

_queues: tuple[dict, dict] = ({}, {})   # phase -> {hunt id: deque of (listing id, ms)}
_cond = threading.Condition()
_workers: list[threading.Thread] = []
_stopping = False


def submit(pairs, phase: int = 0, ms: int = 0) -> None:
    """Queue (hunt id, listing id) pairs. Returns immediately."""
    with _cond:
        for hunt_id, listing_id in pairs:
            _queues[phase].setdefault(hunt_id, deque()).append((listing_id, ms))
        _cond.notify_all()


def pending() -> int:
    with _cond:
        return sum(len(q) for phase in _queues for q in phase.values())


def _take():
    with _cond:
        while not _stopping and not any(_queues):
            _cond.wait()
        if _stopping:
            return None
        phase = 0 if _queues[0] else 1
        hunt_id = next(iter(_queues[phase]))
        work = _queues[phase].pop(hunt_id)
        listing_id, ms = work.popleft()
        if work:   # to the back of the line: hunts take turns
            _queues[phase][hunt_id] = work
        return phase, hunt_id, listing_id, ms


def _work() -> None:
    while (job := _take()) is not None:
        phase, hunt_id, listing_id, ms = job
        try:
            carried = run(hunt_id, listing_id, phase, ms)
            if carried is not None:
                submit([(hunt_id, listing_id)], 1, carried)
        except Exception as e:
            # One bad listing must never kill a worker.
            logger.error(f"Pipeline failed for hunt {hunt_id} listing {listing_id}: {e}",
                         exc_info=True)


def start(workers: int) -> None:
    global _stopping
    with _cond:
        if _workers:
            return
        _stopping = False
        for i in range(max(1, workers)):
            _workers.append(threading.Thread(target=_work, name=f"pipeline-{i + 1}", daemon=True))
            _workers[-1].start()
    logger.info(f"Pipeline started with {len(_workers)} worker(s)")


def stop() -> None:
    global _stopping
    with _cond:
        _stopping = True
        _workers.clear()
        _cond.notify_all()


from dealcourier.pipeline import ai, components, decide, rules  # noqa: E402  (they import Component)

REGISTRY: dict[str, Component] = {
    "geocode": components.Geocode(),
    "rules": rules.Rules("rules", {"distance_km"}),
    "comparables": components.Comparables(),
    "location_report": components.LocationReport(),
    "travel": components.Travel(),
    "location_rules": rules.Rules("location_rules", {"geo_report"}),
    "ai_extract": ai.Extract(),
    "marker_rules": rules.Rules("marker_rules", {"filter_results"}, "failed"),
    "photo_markers": ai.PhotoMarkers(),
    "ai_judge": ai.Judge(),
    "decide": decide.Decide(),
    "route": components.Route(),
}
