"""The scheduler: one thread per connector, paced by what it finds (v3 roadmap §6).

Each connector thread loops: wait for its turn, pick the hunt with the
smallest recent share of this connector (D14), ask that hunt's generator for a
query (a term from its pool, one of its areas, or the shared mailbox), fetch,
hand the sightings to intake, log the action, and set the next gap from what
came back:

* floor `max(min_gap, 2 × response time)`, so a slow site stays slow; ceiling
  five minutes, so every connector looks at least that often;
* new listings → gap ×0.7, nothing new → ×1.25;
* transient errors ×2, blocked ×4, and after three blocked answers in a row a
  circuit breaker that re-probes hourly;
* scaled by the connector's learned hourly yield, then ±20 % jitter;
* a hard cap of `max_per_hour` queries per connector.

There is no cycle: a hunt's alerts arrive as fast as its connectors find them.
"""

import logging
import random
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import case, delete, func, select

from dealcourier import intake, pipeline
from dealcourier import settings as app_settings
from dealcourier.ai.generation import get_term_pool
from dealcourier.connectors import Query, registry
from dealcourier.db import hunts
from dealcourier.db.engine import get_session
from dealcourier.db.models import ActionLog, ActionRollup, SearchItem
from dealcourier.pipeline.config import generators
from dealcourier.scheduler import term_scoring
from dealcourier.timeutil import utc_now

logger = logging.getLogger("dealcourier.scheduler")

CONNECTORS = registry()
CEILING = 300.0             # every connector interacts at least every 5 minutes
BREAKER_AFTER = 3           # blocked answers in a row...
BREAKER_PROBE = 3600.0      # ...then re-probe hourly
SHARE_WINDOW = 6 * 3600     # fair share is measured over the last six hours
SETTLE_AFTER = 1800         # stop waiting for a term's verdicts after 30 minutes
FULL_DAYS = 30              # the action log is kept in full this long (D15)
ROLLED_KEY = "action_log_rolled_through"
CALIBRATED_KEY = "calibrated_on"

clock = time.monotonic      # patched by the pacing simulation in the tests

_workers: dict[str, "Worker"] = {}
_stop = threading.Event()
_paused = False


def next_gap(gap: float, floor: float, new: int = 0, error: str | None = None) -> float:
    """The connector's base gap after one answer, within [floor, CEILING]."""
    factor = 4 if error == "blocked" else 2 if error else 0.7 if new else 1.25
    return min(max(gap * factor, floor), CEILING)


@dataclass
class Pending:
    """A text query whose listings are still being judged. Its term is scored
    once they are, because the reward is relevance (term_scoring)."""

    at: float
    hunt_id: int
    term: str
    ids: list[int]
    seconds: float
    decay: float


class Worker:
    """One connector's thread and its pacing state."""

    def __init__(self, name: str, cls):
        self.name, self.cls = name, cls
        self.gap = cls.min_gap
        self.response = 0.0             # rolling seconds per query, gap excluded
        self.next_at = clock() + random.uniform(0, 10)   # staggered start
        self.blocked = 0
        self.share: dict[int, float] = {}   # queries served per hunt, fair-queued
        self.recent: deque = deque()    # (time, hunt id) of the last six hours, for display
        self.hour: deque = deque()      # times of the last hour's queries
        self.served: dict[int, float] = {}
        self.areas: dict[tuple, float] = {}
        self.priority: deque = deque()  # hunts asked for by "run now"
        self.forced = False             # one step regardless of pause
        self.pending: list[Pending] = []
        self.matched: dict[int, list[int]] = {}   # the current action's new listings, per hunt
        self.profile: dict[int, float] = {}
        self.profile_at = -1e9
        self.busy: dict | None = None
        self.last: dict | None = None
        self.wake = threading.Event()
        self.connector = None

    @property
    def floor(self) -> float:
        return max(self.cls.min_gap, 2 * self.response)

    # ─── The loop ───────────────────────────────────────────────────

    def run(self) -> None:
        while not _stop.is_set():
            try:
                self.settle()
                wait = self.wait()
                if wait > 0:
                    self.wake.wait(min(wait, 30))
                    self.wake.clear()
                    continue
                self.step()
            except Exception as e:
                logger.error(f"{self.name}: scheduler step failed: {e}", exc_info=True)
                self.next_at = clock() + CEILING
        self.settle(final=True)
        if self.connector is not None:
            self.connector.close()

    def off(self) -> str | None:
        """Why this connector is not querying at all, or None."""
        if not (self.cls.sources or {self.name}) & set(app_settings.get_enabled_shops()):
            return "off"
        if not self.cls.configured():
            return "off"
        return "paused" if _paused else None

    def wait(self) -> float:
        """Seconds until the next query may go out."""
        reason = self.off()
        if reason == "off" or (reason and not self.forced):
            return 30.0
        if self.forced:
            return 0.0
        now = clock()
        while self.hour and self.hour[0] < now - 3600:
            self.hour.popleft()
        if len(self.hour) >= self.cls.max_per_hour:
            return self.hour[0] + 3600 - now
        return self.next_at - now

    def step(self) -> dict | None:
        """Ask one query; returns the logged action, or None if no hunt wants one."""
        self.forced = False
        if self.connector is None:
            self.connector = self.cls()
        session = get_session()
        try:
            job = self.job(session)
        finally:
            session.close()
        if job is None:
            self.next_at = clock() + 60     # nothing to ask; look again in a minute
            return None
        hunt, query, label, decay = job
        self.matched = {}
        self.busy = {"hunt_id": hunt.id if hunt else None, "hunt": hunt.name if hunt else None,
                     "query": label}
        try:
            found, new, error, seconds, retry_after = self.act(hunt, query, label, decay)
        finally:
            self.busy = None
        self.pace(new, error, seconds, retry_after)
        return self.log(hunt, query.type, label, seconds, error, found, new,
                        [[h, i] for h, ids in self.matched.items() for i in ids])

    # ─── Fair share and generators ──────────────────────────────────

    def job(self, session):
        """(hunt, query, label, term decay) for the next query, or None."""
        if "inbox" in self.cls.query_types:
            return None, Query("inbox"), "inbox", None
        eligible = [item for item in session.scalars(select(SearchItem).where(SearchItem.enabled == True))
                    if self.name in (item.platforms or []) and self.generator(item)]
        if not eligible:
            return None
        now = clock()
        while self.recent and self.recent[0][0] < now - SHARE_WINDOW:
            self.recent.popleft()
        # Fair queuing: the hunt served least goes next. A hunt that is new
        # or back from a pause joins at the lowest current count rather than
        # at its own, or it would have the connector to itself until it had
        # caught up with everyone else's history.
        par = min((self.share[h.id] for h in eligible if h.id in self.share), default=0.0)
        for h in eligible:
            self.share[h.id] = max(self.share.get(h.id, par), par)
        by_id = {h.id: h for h in eligible}
        order = [by_id[h] for h in self.priority if h in by_id]
        self.priority.clear()
        order += sorted(eligible, key=lambda h: (self.share[h.id], self.served.get(h.id, 0.0)))
        for hunt in order:
            made = getattr(self, self.generator(hunt))(session, hunt)
            if made is not None:
                self.recent.append((now, hunt.id))
                self.share[hunt.id] += 1
                self.served[hunt.id] = now
                # Plain data: the session closes before the fetch.
                return (SimpleNamespace(id=hunt.id, name=hunt.name), *made)
        return None

    def generator(self, hunt) -> str | None:
        """Which of the hunt's generators this connector can answer; places first."""
        gens = generators(hunt)
        if "areas" in gens and "area" in self.cls.query_types:
            return "area_query"
        if "terms" in gens and "text" in self.cls.query_types:
            return "text_query"
        return None

    def text_query(self, session, hunt):
        pool = get_term_pool(hunt)
        waiting = {p.term for p in self.pending if p.hunt_id == hunt.id}
        # Not a term already in flight: its last use is only recorded once
        # its verdicts are in, so the cold-start order would pick it again.
        tune = term_scoring.tuning(hunt)
        term = term_scoring.pick([t for t in pool if t not in waiting] or pool,
                                 term_scoring.get_stats(session, hunt.id, self.name), tune=tune)
        return None if term is None else (Query("text", {"term": term}), term, tune.decay)

    def area_query(self, session, hunt):
        from dealcourier.realestate import scrape
        from dealcourier.pipeline.config import Criteria

        criteria = Criteria.from_item(hunt)
        if not criteria.areas:
            return None
        area = min(criteria.areas, key=lambda a: self.areas.get((hunt.id, a.label), 0.0))
        self.areas[(hunt.id, area.label)] = clock()
        known = scrape.known_ids(session, hunt.id, self.name)
        return scrape.area_query(area, criteria, known), area.label, None

    # ─── Fetch and store ────────────────────────────────────────────

    def act(self, hunt, query: Query, label: str, decay):
        """(found, new, error, seconds, retry_after) for one query. New counts
        rows new to any hunt: an area answer serves every hunt it covers."""
        if query.type == "inbox":
            from dealcourier.realestate import mailalerts

            r = mailalerts.poll(self.connector)
            self.matched = r.get("matched") or {}
            return r["listings"], r.get("new", 0), r["error"], r["seconds"], None
        answer = self.connector.fetch(query)
        hunt_id = hunt.id
        try:
            matched = intake.submit(intake.Batch(
                answer.sightings, query, hunt_id, label if query.type == "text" else None,
                source=self.name, present=answer.present)).result()
        except Exception as e:
            logger.error(f"Storing {self.name} results for '{label}' failed: {e}")
            matched = {}
        self.matched = matched
        if query.type == "text":
            self.pending.append(Pending(clock(), hunt_id, label, matched.get(hunt_id, []),
                                        answer.seconds, decay))
        new = sum(len(ids) for ids in matched.values())
        return len(answer.sightings), new, answer.error, answer.seconds, answer.retry_after

    def pace(self, new: int, error: str | None, seconds: float, retry_after: float | None) -> None:
        now = clock()
        self.hour.append(now)
        if seconds > 0:
            self.response = seconds if not self.response else 0.7 * self.response + 0.3 * seconds
        self.blocked = self.blocked + 1 if error == "blocked" else 0
        self.gap = next_gap(self.gap, self.floor, new, error)
        wait = min(max(self.gap * self.hour_factor() * random.uniform(0.8, 1.2), self.floor), CEILING)
        if retry_after:
            wait = max(wait, retry_after)
        if self.blocked >= BREAKER_AFTER:
            logger.warning(f"{self.name}: blocked {self.blocked} times in a row; next probe in an hour")
            wait = BREAKER_PROBE
        self.next_at = now + wait

    def hour_factor(self) -> float:
        """How much longer than usual to wait at this hour of day (0.5-2),
        from the last two weeks of this connector's yield per hour (UTC)."""
        if clock() - self.profile_at > 3600:
            self.profile_at = clock()
            session = get_session()
            try:
                rows = session.execute(
                    select(func.strftime("%H", ActionLog.at), func.count(), func.sum(ActionLog.new))
                    .where(ActionLog.connector == self.name,
                           ActionLog.at >= utc_now() - timedelta(days=14))
                    .group_by(func.strftime("%H", ActionLog.at))).all()
            finally:
                session.close()
            total = sum(n for _, n, _ in rows)
            overall = sum(new or 0 for _, _, new in rows) / total if total else 0
            self.profile = {int(hour): min(max(overall / ((new or 0) / n) if new else 2.0, 0.5), 2.0)
                            for hour, n, new in rows if overall and n >= 20}
        return self.profile.get(utc_now().hour, 1.0)

    def log(self, hunt, action: str, label: str, seconds: float, error, found: int, new: int,
            listings: list | None = None) -> dict:
        entry = {"at": utc_now(), "connector": self.name, "hunt_id": hunt.id if hunt else None,
                 "action": action, "query": label[:200], "duration_ms": round(seconds * 1000),
                 "result": "error" if error else "ok", "error_class": error,
                 "found": found, "new": new, "listings": listings or None}
        session = get_session()
        try:
            session.add(ActionLog(**entry))
            session.commit()
        finally:
            session.close()
        self.last = {**{k: v for k, v in entry.items() if k != "listings"}, "at": entry["at"].isoformat(),
                     "hunt": hunt.name if hunt else None}
        counts = f"{error + ' error':>20}" if error else f"{found:>4} found, {new:>4} new"
        logger.info(f"{self.name:<11} {counts}  ·  {label}" + (f"  ({hunt.name})" if hunt else ""))
        return entry

    # ─── Term rewards ───────────────────────────────────────────────

    def settle(self, final: bool = False) -> None:
        """Score the terms whose listings have all been judged (or waited
        long enough). Empty answers are scored too: a term going quiet is
        exactly the signal that should demote it."""
        if not self.pending:
            return
        now = clock()
        session = get_session()
        try:
            keep = []
            for hunt_id in {p.hunt_id for p in self.pending}:
                mine = [p for p in self.pending if p.hunt_id == hunt_id]
                try:
                    verdicts = _verdicts(session, hunt_id, [i for p in mine for i in p.ids])
                except Exception:       # the hunt was deleted meanwhile
                    continue
                for p in mine:
                    seen = [verdicts[i] for i in p.ids if i in verdicts]
                    if not final and now - p.at < SETTLE_AFTER and any(v.state == "new" for v in seen):
                        keep.append(p)
                        continue
                    term_scoring.record_observation(
                        session, search_item_id=hunt_id, platform=self.name, term=p.term,
                        commits=len(p.ids), relevant=sum(1 for v in seen if v.is_relevant is True),
                        # Prefiltered listings never reach the model and leave
                        # is_relevant NULL; they say nothing about the term.
                        evaluated=sum(1 for v in seen if v.is_relevant is not None),
                        query_seconds=p.seconds, decay=p.decay)
            session.commit()
            self.pending = keep
        except Exception as e:
            session.rollback()
            logger.error(f"{self.name}: scoring terms failed: {e}")
        finally:
            session.close()

    def status(self) -> dict:
        now = clock()
        state = (self.off() or ("fetching" if self.busy else "breaker" if self.blocked >= BREAKER_AFTER
                                else "capped" if len(self.hour) >= self.cls.max_per_hour else "waiting"))
        return {"name": self.name, "country": self.cls.country, "state": state,
                "gap": round(self.gap, 1), "floor": round(self.floor, 1),
                "next_in_seconds": max(0, round(self.next_at - now)),
                "actions_last_hour": sum(1 for t in list(self.hour) if t >= now - 3600),
                "cap": self.cls.max_per_hour, "busy": self.busy, "last": self.last,
                "shares": dict(Counter(h for _, h in list(self.recent)))}


def _verdicts(session, hunt_id: int, listing_ids: list[int]) -> dict:
    """listing id -> (state, is_relevant) in one hunt. The commit first drops
    this session's read snapshot, so the workers' verdicts are visible."""
    session.commit()
    t = hunts.table(session.connection(), hunt_id)
    out = {}
    for start in range(0, len(listing_ids), 500):
        out.update({r.listing_id: r for r in session.execute(
            select(t.c.listing_id, t.c.state, t.c.is_relevant)
            .where(t.c.listing_id.in_(listing_ids[start:start + 500])))})
    return out


# ─── Housekeeping ───────────────────────────────────────────────────

def roll_up() -> int:
    """Fold each complete day of the action log into daily rollups, once,
    and drop full rows older than 30 days (D15). Returns days rolled up."""
    session = get_session()
    try:
        today = utc_now().date().isoformat()
        done = app_settings._get(ROLLED_KEY) or ""
        since = datetime.fromisoformat(done) + timedelta(days=1) if done else datetime.min
        days = sorted(d for d in session.scalars(
            select(func.date(ActionLog.at)).where(ActionLog.at >= since).distinct()) if d < today)
        for day in days:
            for connector, hunt_id, n, errors, found, new, ms in session.execute(
                    select(ActionLog.connector, ActionLog.hunt_id, func.count(),
                           func.sum(case((ActionLog.result == "error", 1), else_=0)),
                           func.sum(ActionLog.found), func.sum(ActionLog.new), func.sum(ActionLog.duration_ms))
                    .where(func.date(ActionLog.at) == day)
                    .group_by(ActionLog.connector, ActionLog.hunt_id)):
                session.add(ActionRollup(day=day, connector=connector, hunt_id=hunt_id, actions=n,
                                         errors=errors or 0, found=found or 0, new=new or 0,
                                         duration_ms=ms or 0))
        session.execute(delete(ActionLog).where(ActionLog.at < utc_now() - timedelta(days=FULL_DAYS)))
        session.commit()
        if days:
            app_settings._set(ROLLED_KEY, days[-1])
        return len(days)
    finally:
        session.close()


def _housekeeping() -> None:
    """Every ten minutes: roll up the action log, and re-check Flatfox
    listings whose premium-only period may have ended. Once a day: calibrate
    the pass thresholds."""
    from dealcourier.pipeline import decide
    from dealcourier.realestate import scrape

    while True:
        try:
            roll_up()
            session = get_session()
            try:
                released = scrape.release_priority(session)
                today = utc_now().date().isoformat()
                if app_settings._get(CALIBRATED_KEY) != today:
                    decide.calibrate_all(session)
                    app_settings._set(CALIBRATED_KEY, today)
            finally:
                session.close()
            if released:
                pipeline.submit(released)
        except Exception as e:
            logger.error(f"Scheduler housekeeping failed: {e}")
        if _stop.wait(600):
            return


# ─── Control ────────────────────────────────────────────────────────

def start_scheduler() -> None:
    global _paused
    _paused = app_settings.get_schedule_paused()
    _stop.clear()
    for name, cls in CONNECTORS.items():
        worker = _workers[name] = Worker(name, cls)
        threading.Thread(target=worker.run, name=f"conn-{name}", daemon=True).start()
    threading.Thread(target=_housekeeping, name="housekeeping", daemon=True).start()
    logger.info(f"Scheduler started{' PAUSED' if _paused else ''}: one thread per connector "
                f"({', '.join(_workers)})")


def stop_scheduler() -> None:
    _stop.set()
    for worker in _workers.values():
        worker.wake.set()
    _workers.clear()
    logger.info("Scheduler stopped")


def set_paused(paused: bool) -> bool:
    """Pause or resume every connector. Persisted: a paused scheduler that
    silently resumed on reboot would be worse than no pause button."""
    global _paused
    app_settings.set_schedule_paused(paused)
    _paused = paused
    for worker in _workers.values():
        worker.wake.set()
    logger.info(f"Scheduler {'paused' if paused else 'resumed'}")
    return paused


def set_connector_paused(name: str, paused: bool) -> None:
    """A connector is paused by switching its sources off (the shop toggles)."""
    cls = CONNECTORS[name]
    sources = cls.sources or {cls.name}
    enabled = set(app_settings.get_enabled_shops())
    app_settings.set_enabled_shops(list(enabled - sources if paused else enabled | sources))
    if name in _workers:
        _workers[name].wake.set()


def run_now(connector: str | None = None, hunt: SearchItem | None = None) -> list[str]:
    """Query now: every connector, one connector, or every connector a hunt
    uses (that hunt first). Runs once even while paused. Returns the
    connectors woken."""
    woken = []
    for worker in _workers.values():
        if connector and worker.name != connector:
            continue
        if hunt is not None:
            if worker.name not in (hunt.platforms or []):
                continue
            worker.priority.append(hunt.id)
        worker.forced = True
        worker.wake.set()
        woken.append(worker.name)
    return woken


def get_scheduler_status() -> dict:
    return {"paused": _paused, "queued_evaluations": pipeline.pending(),
            "connectors": [w.status() for w in _workers.values()]}
