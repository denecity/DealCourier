"""What a hunt is doing, read from what it already stored (docs/mcp-analytics-spec.md §3-7).

Everything here reads: the hunt's table (one row per listing with every
stage's outputs), the judgements, the action log, the term statistics and
the feedback labels. Nothing calls a model except `simulate` in full mode,
and nothing writes except `add_label`.

One vocabulary: every value is named as the hunt's metric is, and computed
by the same code that gates the listing (pipeline/metrics), so a number here
is the number the pipeline would use. A formula is evaluated with the hunt's
current definition; `current` on an evaluation says whether the listing was
judged under the current configuration.
"""

import base64
import copy
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select

from dealcourier.db import hunts, versions
from dealcourier.db.models import (ActionLog, EvaluationLabel, Judgement, Listing, SearchItem,
                                   SearchTermStat, TriageLog)
from dealcourier.pipeline import config, decide, metrics, registry, validation
from dealcourier.timeutil import utc_now

MAX_ROWS = 100
DEFAULT_DAYS = 14
LABELS = ("good", "bad", "maybe")
AI_STEPS = ("ai_extract", "photo_markers", "ai_judge")
LOOKUP_STEPS = ("location_report", "travel", "comparables")
# What a component's failure looks like in its outputs.
L = Listing.__table__


class AnalyticsError(ValueError):
    pass


# ─── Rows ──────────────────────────────────────────────────────────

class Row(hunts.Item):
    """A listing as one hunt has it, plus what analytics names: platform,
    alerted, label, stage, evaluation_id."""

    def __getattr__(self, key):
        extra = self.__dict__.get("_extra", {})
        if key in extra:
            return extra[key]
        return super().__getattr__(key)


EXTRA_FIELDS = ("platform", "alerted", "label", "stage", "evaluation_id", "config_version", "current")


def _chunks(ids, n=800):
    ids = list(ids)
    for i in range(0, len(ids), n):
        yield ids[i:i + n]


def steps_of(hunt) -> list[str]:
    """The hunt's components in the order the pipeline runs them."""
    from dealcourier import pipeline

    names = [n for n in config.components(hunt) or list(metrics.DEFAULT_STEPS) if n in pipeline.REGISTRY]
    return [s.name for s in pipeline.order([pipeline.REGISTRY[n] for n in names])]


def stage_of(row: dict, steps: list[str]) -> str:
    """The last pipeline stage the listing reached: `alerted` past decide."""
    if row.get("state") == "passed" or row.get("unpassed_at") is not None:
        return "alerted" if row.get("notified_at") is not None else "decide"
    if row.get("state") == "new":
        return "pending"
    by = row.get("rejected_by")
    return by if by in steps else "rules"


def reached(stage: str, step: str, steps: list[str]) -> bool:
    if stage in ("alerted", "decide"):
        return True
    if stage == "pending" or step not in steps or stage not in steps:
        return False
    return steps.index(step) <= steps.index(stage)


def is_alert(row: dict) -> bool:
    """The model passed it (an unpass by the user does not undo that)."""
    return row.get("state") == "passed" or row.get("unpassed_at") is not None


def load(session, hunt, since=None, until=None, decided: bool = True, ids=None) -> list[Row]:
    """The hunt's listings matched in the window, as Rows, newest first."""
    t = hunts.table(session.connection(), hunt.id)
    if t is None:
        return []
    where = []
    if since is not None:
        where.append(t.c.matched_at >= since)
    if until is not None:
        where.append(t.c.matched_at < until)
    if decided:
        where.append(t.c.state != "new")
    if ids is not None:
        where.append(t.c.listing_id.in_(list(ids)))
    found = [dict(r) for r in session.execute(select(t).where(*where).order_by(t.c.matched_at.desc()))
             .mappings()]
    listings = {}
    for chunk in _chunks([r["listing_id"] for r in found]):
        listings.update({r["id"]: dict(r) for r in session.execute(select(L).where(L.c.id.in_(chunk))).mappings()})
    judged = latest_judgements(session, hunt.id, [r["listing_id"] for r in found])
    labels = latest_labels(session, hunt.id)
    steps, now_version = steps_of(hunt), config.version(hunt)
    out = []
    for r in found:
        listing = listings.get(r["listing_id"])
        if listing is None:
            continue
        row = {k: v for k, v in r.items() if k != "listing_id"}
        j = judged.get(r["listing_id"])
        item = Row(None, hunt.id, listing, row)
        item.__dict__["_extra"] = {
            "platform": listing["source"], "alerted": is_alert(row),
            "label": (labels.get(r["listing_id"]) or {}).get("label"),
            "stage": stage_of(row, steps), "evaluation_id": j["id"] if j else None,
            "config_version": j["config_version"] if j else None,
            "current": row.get("pipeline_version") == now_version}
        out.append(item)
    return out


def latest_judgements(session, hunt_id: int, listing_ids) -> dict[int, dict]:
    """listing id -> its latest judgement; one recorded before versions gets
    the version its pipeline version was saved under, where one was."""
    from dealcourier.db.models import HuntVersion

    by_pipeline = dict(session.execute(select(HuntVersion.pipeline_version, func.max(HuntVersion.id))
                                       .where(HuntVersion.hunt_id == hunt_id)
                                       .group_by(HuntVersion.pipeline_version)).all())
    out = {}
    for chunk in _chunks(listing_ids):
        ids = session.execute(select(func.max(Judgement.id)).where(
            Judgement.hunt_id == hunt_id, Judgement.listing_id.in_(chunk))
            .group_by(Judgement.listing_id)).scalars().all()
        for j in session.execute(select(Judgement.id, Judgement.listing_id, Judgement.config_version,
                                        Judgement.pipeline_version, Judgement.at)
                                 .where(Judgement.id.in_(ids))).mappings():
            out[j["listing_id"]] = {**j, "config_version": j["config_version"]
                                    or by_pipeline.get(j["pipeline_version"])}
    return out


def latest_labels(session, hunt_id: int, since=None) -> dict[int, dict]:
    """listing id -> its latest label row (the latest wins)."""
    q = select(EvaluationLabel).where(EvaluationLabel.hunt_id == hunt_id).order_by(EvaluationLabel.id)
    if since is not None:
        q = q.where(EvaluationLabel.at >= since)
    return {lab.listing_id: {"label": lab.label, "reason": lab.reason, "tags": lab.tags or [],
                             "at": lab.at, "user_id": lab.user_id, "source": lab.source, "id": lab.id,
                             "evaluation_id": lab.judgement_id}
            for lab in session.scalars(q)}


# ─── Gates ─────────────────────────────────────────────────────────

@dataclass
class Judge:
    """A hunt's configuration, ready to judge stored rows with."""

    hunt: object
    found: list = field(default_factory=list)
    env: object = None
    steps: list = field(default_factory=list)
    plan: dict = field(default_factory=dict)
    last: dict = field(default_factory=dict)       # gate name -> its last stage
    order: list = field(default_factory=list)      # gates in pipeline order
    rules: dict = field(default_factory=dict)
    weights: dict = field(default_factory=dict)
    bar: float | None = None

    @classmethod
    def of(cls, hunt) -> "Judge":
        found = metrics.of(hunt)
        steps = steps_of(hunt)
        plan = metrics.plan(found, steps)
        last, order = {}, []
        for stage in metrics.STAGES:
            for m, is_last in plan.get(stage, []):
                if m["name"] not in [g["name"] for g in order]:
                    order.append(m)
                if is_last:
                    last[m["name"]] = stage
        return cls(hunt, found, metrics.Env(metrics.Env.of(hunt).criteria, found), steps, plan, last, order,
                   config.rules(hunt), config.weights(hunt), decide.threshold(hunt))

    def gate(self, item, m) -> str:
        """pass | fail | unknown_pass | unknown_fail for one gate."""
        verdict = metrics.check(m, metrics.value(item, m, self.env))
        if verdict is metrics.UNKNOWN:
            stage = getattr(item, "stage", None)
            at_last = stage is None or reached(stage, self.last.get(m["name"], "decide"), self.steps)
            return "unknown_fail" if m["if_unknown"] == "fail" and at_last else "unknown_pass"
        return "fail" if verdict else "pass"

    def failed(self, item) -> list[str]:
        return [m["name"] for m in self.order if self.gate(item, m) in ("fail", "unknown_fail")]


# ─── Simulated verdicts ────────────────────────────────────────────

def verdict(item, judge: Judge, have: set[str]) -> dict:
    """The verdict the pipeline would reach on this row under `judge`'s
    configuration, from stored outputs only. `have` is the components whose
    outputs can be used; reaching one that is not there is `undecided`."""
    from dealcourier.pipeline.rules import CHECKS

    rank = None
    for step in judge.steps:
        if step in AI_STEPS + LOOKUP_STEPS and step not in have:
            return {"state": "undecided", "by": step, "reason": f"needs {step}", "rank": rank}
        if step == "photo_markers" and (getattr(item, "reject_reason", None) or "").startswith("duplicate of") \
                and getattr(item, "rejected_by", None) == "photo_markers":
            return {"state": "rejected", "by": step, "reason": item.reject_reason, "rank": rank}
        if step not in metrics.STAGES:
            continue
        state = "rejected" if step in ("rules", "location_rules") else "failed"
        for rule in judge.rules.get(step, []):
            check = CHECKS.get(rule["check"])
            reason = check(item, rule) if check else None
            if reason is metrics.UNKNOWN:
                reason = None if rule.get("if_unknown") != "fail" else f"{rule['check']} unknown"
            if reason:
                return {"state": state, "by": step, "reason": reason, "rank": rank, "gate": rule["check"]}
        if step == "decide":
            rank = decide.rank(item, judge.weights)
        for m, last in judge.plan.get(step, []):
            reason = metrics.gate(item, m, last, judge.env)
            if reason:
                return {"state": state, "by": step, "reason": reason, "rank": rank, "gate": m["name"]}
        if step == "decide" and rank is not None and judge.bar is not None and rank < judge.bar:
            return {"state": "failed", "by": step, "reason": f"rank {rank:g} below {judge.bar:g}", "rank": rank,
                    "gate": "rank"}
    return {"state": "passed", "by": None, "reason": None, "rank": rank}


def stored_have(item, steps: list[str]) -> set[str]:
    """The components whose outputs the stored row has."""
    stage = item.stage
    return {s for s in steps if reached(stage, s, steps)}


# ─── Distributions ─────────────────────────────────────────────────

def _q(values: list[float], p: float) -> float:
    values = sorted(values)
    k = (len(values) - 1) * p
    lo, hi = math.floor(k), math.ceil(k)
    return round(values[lo] + (values[hi] - values[lo]) * (k - lo), 2)


def distribution(m: dict, values: list) -> dict:
    n = len(values)
    known = [v for v in values if v is not None]
    out = {"count": n, "null_rate": round(1 - len(known) / n, 3) if n else None}
    if m["type"] in ("number", "score"):
        nums = [float(v) for v in known]
        if nums:
            out.update(min=round(min(nums), 2), p10=_q(nums, 0.1), median=_q(nums, 0.5), p90=_q(nums, 0.9),
                       max=round(max(nums), 2))
    elif m["type"] == "bool":
        out.update(true=sum(v is True for v in known), false=sum(v is False for v in known), null=n - len(known))
    elif m["type"] == "choice":
        out["options"] = dict(Counter(str(v) for v in known).most_common())
    if n and not known:
        out["always_null"] = True
    return out


def histogram(values: list[float]) -> dict[str, int]:
    found = Counter(min(int(v // 5) * 5, 95) for v in values if v is not None)
    return {f"{b}-{b + 4 if b < 95 else 100}": found[b] for b in range(0, 100, 5) if found[b]}


def precision(rows: list, alerted=lambda r: r.alerted) -> dict:
    good = sum(1 for r in rows if alerted(r) and r.label == "good")
    bad = sum(1 for r in rows if alerted(r) and r.label == "bad")
    missed = sum(1 for r in rows if not alerted(r) and r.label == "good")
    return {"good": good, "bad": bad, "maybe": sum(1 for r in rows if alerted(r) and r.label == "maybe"),
            "unrated": sum(1 for r in rows if alerted(r) and r.label is None),
            "precision": round(good / (good + bad), 3) if good + bad else None, "missed": missed}


def _days(rows: list) -> float:
    times = [r.matched_at for r in rows if r.matched_at is not None]
    return max(1.0, (max(times) - min(times)).total_seconds() / 86400) if times else 1.0


def _window(since, until) -> tuple[datetime, datetime]:
    until = until or utc_now()
    return since or until - timedelta(days=DEFAULT_DAYS), until


# ─── Feature 3: get_hunt_stats ────────────────────────────────────

GROUPS = ("day", "platform", "area", "term")


def stats(session, hunt, since=None, until=None, group_by: str | None = None) -> dict:
    since, until = _window(since, until)
    if group_by is not None and group_by not in GROUPS:
        raise AnalyticsError(f"group_by must be one of {', '.join(GROUPS)}")
    rows = load(session, hunt, since, until, decided=False)
    judge = Judge.of(hunt)
    decided = [r for r in rows if r.state != "new"]
    out = {"hunt_id": hunt.id, "since": since.isoformat(timespec="seconds"),
           "until": until.isoformat(timespec="seconds"), "version_id": versions.current_id(session, hunt.id),
           "funnel": funnel(session, hunt, rows, judge, since, until),
           "gates": gate_stats(decided, judge), "metrics": metric_stats(decided, judge),
           "scores": score_stats(decided, judge, since, until),
           "alerts": alert_stats(decided, since, until, latest_labels(session, hunt.id)),
           "errors": error_stats(rows, judge), "cost": cost_stats(session, hunt, since, until)}
    if group_by:
        out["groups"] = grouped(rows, judge, group_by)
    return out


def funnel(session, hunt, rows, judge, since, until) -> list[dict]:
    """Counts per pipeline stage, in order, each with what it lost."""
    found, new = session.execute(select(func.coalesce(func.sum(ActionLog.found), 0),
                                        func.coalesce(func.sum(ActionLog.new), 0)).where(
        ActionLog.hunt_id == hunt.id, ActionLog.at >= since, ActionLog.at < until)).one()
    matched = len(rows)
    shared = int(found) < matched
    out = [{"stage": "scraped", "count": int(found), "lost": None,
            "note": "sightings returned by this hunt's own searches"
                    + ("; most listings arrived through searches shared with other hunts or alert emails, "
                       "which are not counted here" if shared else "")},
           {"stage": "already_seen", "count": matched, "lost": None if shared else int(found) - matched,
            "note": "matched: listings new to this hunt"}]
    dupes = sum(1 for r in rows if (r.reject_reason or "").startswith("duplicate of"))
    out.append({"stage": "deduplicated", "count": matched - dupes, "lost": dupes})
    left = matched - dupes
    stopped = Counter(r.rejected_by for r in rows if r.state in ("rejected", "failed") and r.unpassed_at is None
                      and not (r.reject_reason or "").startswith("duplicate of"))
    pending = sum(1 for r in rows if r.state == "new")
    for step in judge.steps:
        if step == "route":
            continue
        lost = stopped.get(step, 0)
        entry = {"stage": "geocoded" if step == "geocode" else step, "count": left - lost, "lost": lost}
        if step == "geocode":
            entry["no_coordinates"] = sum(1 for r in rows if r.lat is None)
        out.append(entry)
        left -= lost
    out[-1]["pending"] = pending
    alerted = sum(1 for r in rows if r.alerted)
    out.append({"stage": "alerted", "count": alerted, "lost": max(left - pending - alerted, 0),
                "notified": sum(1 for r in rows if r.notified_at is not None)})
    return out


def gate_stats(rows, judge) -> list[dict]:
    out = []
    verdicts = {r.id: {m["name"]: judge.gate(r, m) for m in judge.order} for r in rows}
    for i, m in enumerate(judge.order):
        c = Counter(v[m["name"]] for v in verdicts.values())
        fails = lambda v, name: v[name] in ("fail", "unknown_fail")
        first = sum(1 for v in verdicts.values() if fails(v, m["name"])
                    and not any(fails(v, g["name"]) for g in judge.order[:i]))
        only = sum(1 for v in verdicts.values() if fails(v, m["name"])
                   and sum(fails(v, g["name"]) for g in judge.order) == 1)
        evaluated = c["pass"] + c["fail"]
        entry = {"metric": m["name"], "pass": m["pass"], "if_unknown": m["if_unknown"],
                 "stage": judge.last.get(m["name"]), "evaluated": evaluated, "passed": c["pass"],
                 "failed": c["fail"], "unknown_passed": c["unknown_pass"], "unknown_failed": c["unknown_fail"],
                 "eliminated_first": first, "eliminated_only": only,
                 "eliminated_share": round(first / len(rows), 3) if rows else None}
        if evaluated and not c["fail"] and not c["unknown_fail"]:
            entry["never_fails"] = True
        out.append(entry)
    return out


def metric_stats(rows, judge) -> dict:
    out = {}
    for m in judge.found:
        if m["type"] == "text":
            values = [metrics.value(r, m, judge.env) for r in rows]
            out[m["name"]] = {"type": "text", "count": len(values),
                              "null_rate": round(sum(v is None for v in values) / len(values), 3) if values else None}
            continue
        out[m["name"]] = {"type": m["type"], **distribution(m, [metrics.value(r, m, judge.env) for r in rows])}
    return out


def score_stats(rows, judge, since, until) -> dict:
    days = max(1.0, (until - since).total_seconds() / 86400)
    out = {"threshold": judge.bar, "rank": {"histogram": histogram([r.rank for r in rows])}}
    for m in judge.found:
        if m["type"] == "score":
            out[m["name"]] = {"weight": m["weight"],
                              "histogram": histogram([metrics.value(r, m, judge.env) for r in rows])}
    above = [r for r in rows if r.rank is not None and judge.bar is not None and r.rank >= judge.bar]
    out["rank"]["above_threshold"] = len(above)
    out["rank"]["above_threshold_per_day"] = round(len(above) / days, 2)
    per_day = Counter(r.matched_at.date().isoformat() for r in above if r.matched_at)
    out["rank"]["above_threshold_by_day"] = dict(sorted(per_day.items()))
    return out


def alert_stats(rows, since, until, labels: dict | None = None) -> dict:
    days = max(1.0, (until - since).total_seconds() / 86400)
    alerts = [r for r in rows if r.alerted]
    by_day = Counter(r.matched_at.date().isoformat() for r in alerts if r.matched_at)
    return {"count": len(alerts), "per_day": round(len(alerts) / days, 2), "by_day": dict(sorted(by_day.items())),
            "by_platform": dict(Counter(r.platform for r in alerts).most_common()),
            "labels": precision(rows),
            "tags": dict(Counter(t for r in rows for t in ((labels or {}).get(r.id) or {}).get("tags") or [])
                         .most_common())}


def error_stats(rows, judge) -> dict:
    out = {}

    def add(kind, row):
        entry = out.setdefault(kind, {"count": 0, "example_listing_id": row.id})
        entry["count"] += 1

    stale = utc_now() - timedelta(hours=1)
    anchors = len(judge.env.criteria.anchors) if judge.env.criteria else 0
    for r in rows:
        if r.lat is None:
            add("geocode_failed", r)
        trips = (r.geo_report or {}).get("commutes") if isinstance(r.geo_report, dict) else None
        if trips is not None:
            if len(trips) < anchors or any(t.get("minutes") is None for t in trips):
                add("routing_failed", r)
            elif any(t.get("estimated") for t in trips):
                add("routing_estimated", r)
        if r.state == "new" and r.matched_at and r.matched_at < stale:
            add("stuck_pending_model", r)
        if isinstance(r.image_analysis, dict) and r.image_analysis.get("error"):
            add("photo_fetch_failed" if "download" in r.image_analysis["error"] else "vision_failed", r)
        if r.state != "new" and reached(r.stage, "ai_judge", judge.steps) and "ai_judge" in judge.steps \
                and r.stage in ("decide", "alerted") and getattr(r, "rating_overall", None) is None:
            add("judge_without_score", r)
    return out


def cost_stats(session, hunt, since, until) -> dict:
    j = Judgement
    rows = session.execute(select(j.model, func.count(), func.sum(j.cost_usd), func.avg(j.duration_ms)).where(
        j.hunt_id == hunt.id, j.at >= since, j.at < until, j.model.is_not(None)).group_by(j.model)).all()
    tracked = any(c is not None for _, _, c, _ in rows)
    return {"judged_with_model": sum(n for _, n, _, _ in rows),
            "by_model": [{"model": m, "listings": n, "avg_ms": round(ms or 0)} for m, n, _, ms in rows],
            "cost_usd": round(sum(c or 0 for _, _, c, _ in rows), 4) if tracked else None,
            "note": "Counts listings that reached a model stage (each costs 1-3 calls: extract, photos, "
                    "judge). Per-call cost and tokens are not tracked yet."}


def grouped(rows, judge, by: str) -> dict:
    key = {"day": lambda r: r.matched_at.date().isoformat() if r.matched_at else None,
           "platform": lambda r: r.platform,
           "area": lambda r: registry.FUNCTION_BY_NAME["area_label"].impl(r, judge.env),
           "term": lambda r: r.search_term}[by]
    out = defaultdict(lambda: {"matched": 0, "stopped": Counter(), "alerted": 0, "pending": 0})
    for r in rows:
        g = out[str(key(r))]
        g["matched"] += 1
        if r.state == "new":
            g["pending"] += 1
        elif r.alerted:
            g["alerted"] += 1
        else:
            g["stopped"][r.rejected_by or "unknown"] += 1
    return {k: {**v, "stopped": dict(v["stopped"])} for k, v in sorted(out.items())}


# ─── Save-time warnings from history (§1.4) ───────────────────────

def history_warnings(session, hunt, found: list[dict]) -> list[str]:
    rows = load(session, hunt, utc_now() - timedelta(days=30))
    if not rows:
        return []
    env = metrics.Env(metrics.Env.of(hunt).criteria, found)
    recent, week = rows[:50], [r for r in rows if r.matched_at and r.matched_at >= utc_now() - timedelta(days=7)]
    out = []
    for m in found:
        values = [metrics.value(r, m, env) for r in recent]
        if m["pin"] and len(recent) >= 10 and all(v is None for v in values):
            out.append(f"{m['name']}: pinned but null on all of the last {len(recent)} evaluations"
                       + (" (an asked metric fills in as listings are judged)" if m["ask"] else ""))
        if not m["pass"]:
            continue
        if m["if_unknown"] == "pass" and len(recent) >= 10 and sum(v is None for v in values) > len(recent) / 2:
            out.append(f"{m['name']}: gate with if_unknown pass, but its value was unknown for "
                       f"{sum(v is None for v in values)} of the last {len(recent)} listings, which all passed it")
        week_values = [metrics.value(r, m, env) for r in week]
        checked = [v for v in week_values if v is not None]
        if len(checked) >= 20 and not any(metrics.check(m, v) for v in checked):
            out.append(f"{m['name']}: gate passed all {len(checked)} listings it checked in the last 7 days")
    return out


# ─── Feature 4: list_evaluations / get_evaluation ─────────────────

BASE_FIELDS = ("id", "url", "title", "platform", "price", "first_seen", "reasoning", "failed_gates", "photos",
               "rank", "state", "stage", "label", "alerted", "evaluation_id", "config_version", "current",
               "reject_reason")


def _cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(json.dumps({"o": offset}).encode()).decode()


def _offset(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        return int(json.loads(base64.urlsafe_b64decode(cursor.encode()))["o"])
    except Exception:
        raise AnalyticsError("cursor is not one this tool returned") from None


def check_where(hunt, where: str) -> None:
    """A where filter is checked like a formula, with the same errors."""
    m = {"name": "where", "type": "bool", "formula": where, "ask": None}
    try:
        metrics.parse(where)
    except metrics.MetricError as e:
        raise AnalyticsError(f"where: {e}") from None
    errors, _ = validation.check_formula(m, validation.Scope.of(hunt), {x["name"]: x for x in metrics.of(hunt)},
                                         extra=set(EXTRA_FIELDS))
    if errors:
        raise AnalyticsError("; ".join(errors))


def field_value(row, name: str, judge: Judge):
    if name == "failed_gates":
        return judge.failed(row)
    if name == "reasoning":
        return {"reasoning": row.eval_reasoning, "pros": row.pros, "cons": row.cons,
                "relevance": row.relevance_reason}
    if name == "photos":
        return {"images": row.images or [], "analysis": row.image_analysis}
    if name == "first_seen":
        return row.first_seen.isoformat(timespec="seconds") if row.first_seen else None
    m = judge.env.by_name.get(name)
    if m is not None:
        return metrics.value(row, m, judge.env)
    return getattr(row, name)


def list_evaluations(session, hunt, where=None, failed_gate=None, stage_reached=None, alerted=None, label=None,
                     since=None, until=None, fields=None, sort=None, order="desc", limit=20, cursor=None) -> dict:
    judge = Judge.of(hunt)
    names = {m["name"] for m in judge.found}
    allowed = names | set(BASE_FIELDS)
    pinned = [m["name"] for m in judge.found if m["pin"]]
    fields = list(dict.fromkeys(fields or (["id", "title", "url", "price"] + pinned
                                           + (["overall"] if "overall" in names else []) + ["failed_gates"])))
    bad = [f for f in fields if f not in allowed]
    if bad:
        raise AnalyticsError(f"unknown field(s) {', '.join(bad)}; fields are the hunt's metric names "
                             f"({', '.join(sorted(names))}) and {', '.join(BASE_FIELDS)}")
    if sort is not None and sort not in allowed:
        raise AnalyticsError(f"cannot sort by {sort}; sort by a metric name or one of {', '.join(BASE_FIELDS)}")
    if failed_gate is not None and failed_gate not in [m["name"] for m in judge.order]:
        raise AnalyticsError(f"{failed_gate} is not a gate of this hunt; gates: "
                             f"{', '.join(m['name'] for m in judge.order) or 'none'}")
    stages = judge.steps + ["alerted"]
    if stage_reached is not None and stage_reached not in stages:
        raise AnalyticsError(f"stage_reached must be one of {', '.join(stages)}")
    if label is not None and label not in LABELS + ("unrated",):
        raise AnalyticsError("label must be good, bad, maybe or unrated")
    if order not in ("asc", "desc"):
        raise AnalyticsError("order must be asc or desc")
    if where:
        check_where(hunt, where)
    limit = min(max(int(limit or 20), 1), MAX_ROWS)
    rows = [r for r in load(session, hunt, since, until) if r.evaluation_id is not None]
    if alerted is not None:
        rows = [r for r in rows if r.alerted is alerted]
    if label is not None:
        rows = [r for r in rows if (r.label is None if label == "unrated" else r.label == label)]
    if stage_reached == "alerted":
        rows = [r for r in rows if r.notified_at is not None]
    elif stage_reached is not None:
        rows = [r for r in rows if reached(r.stage, stage_reached, judge.steps)]
    if failed_gate is not None:
        m = next(g for g in judge.order if g["name"] == failed_gate)
        rows = [r for r in rows if judge.gate(r, m) in ("fail", "unknown_fail")]
    if where:
        rows = [r for r in rows if metrics.evaluate(where, r, judge.env) is True]
    if sort is not None:
        keyed = [(field_value(r, sort, judge), r) for r in rows]
        known = sorted((kv for kv in keyed if kv[0] is not None), key=lambda kv: kv[0], reverse=order == "desc")
        rows = [r for _, r in known] + [r for v, r in keyed if v is None]
    start = _offset(cursor)
    page = rows[start:start + limit]
    return {"total": len(rows), "fields": fields, "version_id": versions.current_id(session, hunt.id),
            "rows": [{f: field_value(r, f, judge) for f in fields} | {"evaluation_id": r.evaluation_id,
                                                                      "config_version": r.config_version,
                                                                      "current": r.current}
                     for r in page],
            "next_cursor": _cursor(start + limit) if start + limit < len(rows) else None}


INCLUDES = ("reasoning", "photos", "raw_listing", "report", "stage_log")


def get_evaluation(session, hunt, evaluation_id: int, include=None) -> dict:
    include = list(include or [])
    bad = [i for i in include if i not in INCLUDES]
    if bad:
        raise AnalyticsError(f"include takes {', '.join(INCLUDES)}, not {', '.join(bad)}")
    j = session.get(Judgement, evaluation_id)
    if j is None or j.hunt_id != hunt.id:
        raise AnalyticsError(f"No evaluation {evaluation_id} in hunt {hunt.id}")
    rows = load(session, hunt, decided=False, ids=[j.listing_id])
    if not rows:
        raise AnalyticsError(f"Listing {j.listing_id} is no longer in hunt {hunt.id}")
    row = rows[0]
    latest = row.evaluation_id == j.id
    if not latest:   # an older evaluation: its own outputs, over the row
        row._row.update(j.outputs or {})
    judge = Judge.of(hunt)
    out = {"evaluation_id": j.id, "hunt_id": hunt.id, "listing_id": row.id, "title": row.title, "url": row.url,
           "platform": row.platform, "price": row.price, "currency": row.currency,
           "evaluated_at": j.at.isoformat(timespec="seconds"), "latest": latest, "state": row.state,
           "stage": row.stage, "reject_reason": row.reject_reason, "rank": row.rank,
           "pipeline_version": j.pipeline_version,
           "config_version": j.config_version or (latest_judgements(session, hunt.id, [row.id]).get(row.id) or {})
           .get("config_version") if latest else j.config_version,
           "current": j.pipeline_version == config.version(hunt), "label": latest_labels(session, hunt.id).get(row.id),
           "metrics": {m["name"]: {"value": metrics.value(row, m, judge.env),
                                   **({"gate": judge.gate(row, m)} if m["pass"] else {})} for m in judge.found},
           "failed_gates": judge.failed(row)}
    if "reasoning" in include:
        out["reasoning"] = field_value(row, "reasoning", judge) | {
            "answers": row.filter_results, "confidence": row.confidence}
    if "photos" in include:
        out["photos"] = field_value(row, "photos", judge)
    if "raw_listing" in include:
        listing = session.get(Listing, row.id)
        out["raw_listing"] = {c.name: getattr(listing, c.key) for c in Listing.__table__.c}
    if "report" in include:
        out["report"] = row.geo_report
    if "stage_log" in include:
        out["stage_log"] = {
            "evaluations": [{"evaluation_id": x.id, "at": x.at.isoformat(timespec="seconds"), "model": x.model,
                             "ms": x.duration_ms, "pipeline_version": x.pipeline_version,
                             "config_version": x.config_version, "state": (x.outputs or {}).get("state"),
                             "reject_reason": (x.outputs or {}).get("reject_reason"),
                             "rejected_by": (x.outputs or {}).get("rejected_by")}
                            for x in session.scalars(select(Judgement).where(
                                Judgement.hunt_id == hunt.id, Judgement.listing_id == row.id).order_by(Judgement.id))],
            "triage": [{"at": t.at.isoformat(timespec="seconds"), "action": t.action, "note": t.note}
                       for t in session.scalars(select(TriageLog).where(
                           TriageLog.hunt_id == hunt.id, TriageLog.listing_id == row.id).order_by(TriageLog.id))]}
    return out


# ─── Feature 5: simulate_hunt ─────────────────────────────────────

SAMPLES = ("recent", "alerted", "near_threshold", "labelled")


def detached(hunt) -> SearchItem:
    """A copy of the hunt outside any session, to judge with."""
    return SearchItem(**{c.key: copy.deepcopy(getattr(hunt, c.key)) for c in SearchItem.__mapper__.column_attrs})


def invalidated(before, after) -> tuple[set[str], list[str]]:
    """Which stored stage outputs the change makes stale, and why."""
    stale, notes = set(), []

    def note(step, why):
        stale.add(step)
        notes.append(f"{why}: {step} rerun required; cheap mode keeps the stored outputs")

    for key, steps in (("eval_hint", ("ai_judge",)), ("knowledge_base", ("ai_extract", "ai_judge")),
                       ("model", ("ai_extract", "ai_judge")), ("vision_model", ("photo_markers",))):
        if getattr(before, key) != getattr(after, key):
            for step in steps:
                note(step, f"{key} changed")
    old = {m["name"]: m for m in metrics.of(before)}
    for m in metrics.of(after):
        o = old.get(m["name"])
        if m["ask"] and m["type"] != "score":
            same = o is not None and all(o.get(k) == m.get(k) for k in ("ask", "sources", "choices", "type"))
            if not same:
                if {"text", "alert"} & set(m["sources"]):
                    note("ai_extract", f"asked metric {m['name']} new or changed")
                if "photos" in m["sources"]:
                    note("photo_markers", f"asked metric {m['name']} new or changed")
        if m["type"] == "score" and (o is None or o.get("ask") != m["ask"]):
            note("ai_judge", f"score {m['name']} new or changed")
    a, b = config.Criteria.from_item(before), config.Criteria.from_item(after)
    if [(x.lat, x.lon) for x in a.anchors] != [(x.lat, x.lon) for x in b.anchors]:
        note("travel", "anchors changed")
    for step in set(steps_of(after)) - set(steps_of(before)):
        note(step, "component added")
    return stale, list(dict.fromkeys(notes))


def sample_rows(session, hunt, sample: str, limit: int) -> list:
    rows = [r for r in load(session, hunt, utc_now() - timedelta(days=90))]
    if sample == "alerted":
        rows = [r for r in rows if r.alerted]
    elif sample == "near_threshold":
        bar = decide.threshold(hunt) or 60
        rows = sorted((r for r in rows if r.rank is not None and abs(r.rank - bar) <= 10),
                      key=lambda r: abs(r.rank - bar))
    elif sample == "labelled":
        rows = [r for r in rows if r.label is not None]
    return rows[:limit]


class Shadow(Row):
    """A row the pipeline may write to freely: nothing reaches the database."""

    def __setattr__(self, key, value):
        self._row[key] = value

    def add_facts(self, **facts) -> None:
        if "address" in facts:
            self._listing["address"] = facts.pop("address")
        self._listing["attributes"] = {**(self._listing.get("attributes") or {}), **facts}

    def commit(self) -> None:
        pass


def simulate(session, hunt, changes: dict, user_id: int, sample: str = "recent", limit: int = 200,
             rerun: str = "cheap", confirm_cost: bool = False) -> dict:
    from pydantic import ValidationError

    from dealcourier.web.routers.search_items import SearchItemUpdate, apply_update

    if sample not in SAMPLES:
        raise AnalyticsError(f"sample must be one of {', '.join(SAMPLES)}")
    if rerun not in ("cheap", "full"):
        raise AnalyticsError("rerun must be cheap or full")
    limit = min(max(int(limit or 200), 1), 1000)
    try:
        data = SearchItemUpdate(**(changes or {}))
    except ValidationError as e:
        raise AnalyticsError(f"changes: {e}") from None
    before = detached(hunt)
    try:
        state = apply_update(session, hunt, data, user_id)
        after = detached(hunt)
    except (metrics.MetricError, LookupError) as e:
        raise AnalyticsError(str(e)) from None
    finally:
        session.rollback()
    session.expire_all()
    stale, notes = invalidated(before, after)
    old_judge, new_judge = Judge.of(before), Judge.of(after)
    rows = sample_rows(session, hunt, sample, limit)
    steps = new_judge.steps
    old_v = {r.id: verdict(r, old_judge, stored_have(r, old_judge.steps)) for r in rows}
    calls = 0
    if rerun == "full":
        need = {r.id for r in rows if stale & set(AI_STEPS) and any(reached(r.stage, s, steps) for s in stale)}
        undecided = [r for r in rows if verdict(r, new_judge, stored_have(r, steps) - stale)["state"] == "undecided"]
        estimate = sum(len(set(AI_STEPS) & set(steps)) for r in rows if r.id in need or r in undecided)
        budget = _budget()
        if estimate > budget and not confirm_cost:
            return {"validation": {"valid": True, "warnings": state["warnings"]}, "invalidated": notes,
                    "needs_confirmation": True, "estimated_model_calls": estimate, "budget": budget,
                    "note": "full mode would exceed the model-call budget; lower limit, use cheap mode, "
                            "or call again with confirm_cost=true"}
        new_v, rows, calls = _full(session, hunt, after, new_judge, rows, stale)
    else:
        new_v = {r.id: verdict(r, new_judge, stored_have(r, steps)) for r in rows}
    return _report(rows, old_v, new_v, before, after, new_judge, state, notes, rerun, calls, sample)


def _budget() -> int:
    from dealcourier.config import get_config

    return int(getattr(get_config(), "simulate_model_budget", 50) or 50)


def _full(session, hunt, after, judge, rows, stale):
    """Rerun what is stale or never ran, for each row, on a shadow copy."""
    from dealcourier import pipeline, users
    from dealcourier.db.engine import get_session

    sim = get_session()
    calls = 0
    try:
        criteria = config.Criteria.from_item(after) if after.property_criteria is not None else None
        ctx = pipeline.HuntContext(after, criteria, users.home(after.owner_id, sim), sim,
                                   pipeline.order([pipeline.REGISTRY[n] for n in judge.steps]),
                                   config.markers(after), config.ratings(after), *config.models(after),
                                   metrics=judge.found, env=judge.env)
        out, shadows = {}, []
        for r in rows:
            item = Shadow(sim, hunt.id, dict(r._listing), dict(r._row))
            item.__dict__["_extra"] = dict(r._extra)
            have = stored_have(r, judge.steps) - stale
            for _ in range(len(judge.steps) + 1):
                v = verdict(item, judge, have)
                if v["state"] != "undecided":
                    break
                step = pipeline.REGISTRY[v["by"]]
                if step.cost in ("ai", "vision"):
                    calls += 1
                if step.run(item, ctx) is None:
                    v = {**v, "reason": f"{v['by']} failed (model unreachable)"}
                    break
                have.add(v["by"])
                if item._row.get("state") == "rejected":   # photo_markers found a duplicate
                    v = {"state": "rejected", "by": v["by"], "reason": item._row.get("reject_reason"), "rank": None}
                    break
            if v["state"] == "passed" or v.get("rank") is None:
                v["rank"] = decide.rank(item, judge.weights)
            out[r.id] = v
            shadows.append(item)
        return out, shadows, calls
    finally:
        sim.rollback()
        sim.close()


def _summary(rows, verdicts, judge) -> dict:
    states = Counter(v["state"] for v in verdicts.values())
    stopped = Counter(v["by"] for v in verdicts.values() if v["state"] in ("rejected", "failed"))
    alerts = [r for r in rows if verdicts[r.id]["state"] == "passed"]
    return {"passed": states["passed"], "rejected": states["rejected"], "failed": states["failed"],
            "undecided": states["undecided"], "stopped_by_stage": dict(stopped),
            "alerts": len(alerts), "alerts_per_day": round(len(alerts) / _days(rows), 2),
            "labels": precision(rows, lambda r: verdicts[r.id]["state"] == "passed")}


def _report(rows, old_v, new_v, before, after, judge, state, notes, rerun, calls, sample) -> dict:
    def flip(r, why_from):
        o, n = old_v[r.id], new_v[r.id]
        return {"id": r.id, "title": r.title, "label": r.label,
                "old_rank": o.get("rank"), "new_rank": n.get("rank"),
                "old_overall": getattr(r, "rating_overall", None),
                "new_overall": r._row.get("rating_overall") if isinstance(r, Shadow) else getattr(r, "rating_overall", None),
                "why": why_from.get("reason"), "gate": why_from.get("gate")}

    newly = [flip(r, old_v[r.id]) for r in rows
             if new_v[r.id]["state"] == "passed" and old_v[r.id]["state"] != "passed"]
    stopped = [flip(r, new_v[r.id]) for r in rows
               if old_v[r.id]["state"] == "passed" and new_v[r.id]["state"] != "passed"]
    old = {m["name"]: m for m in metrics.of(before)}
    keys = ("formula", "ask", "type", "sources", "choices")
    changed = [m for m in judge.found
               if m["name"] not in old or any(old[m["name"]].get(k) != m[k] for k in keys)]
    undecided = Counter(v["by"] for v in new_v.values() if v["state"] == "undecided")
    return {
        "validation": {"valid": True, "warnings": state["warnings"]},
        "invalidated": notes, "rerun": rerun, "model_calls": calls, "sample": sample, "listings": len(rows),
        "before": _summary(rows, old_v, judge), "after": _summary(rows, new_v, judge),
        "flips": {"newly_alerting": newly[:25], "no_longer_alerting": stopped[:25],
                  "newly_alerting_total": len(newly), "no_longer_alerting_total": len(stopped)},
        "undecided": {"count": sum(undecided.values()), "needs": dict(undecided),
                      "note": "listings stopped before a stage the new configuration needs; "
                              "rerun='full' runs it"} if undecided else None,
        "new_metrics": {m["name"]: _new_metric(m, rows, judge) for m in changed},
    }


def _new_metric(m: dict, rows, judge) -> dict:
    """Its distribution over the sample, and over the listings that reached
    the stages filling its inputs: a commute is null for a listing rejected
    on price before travel ran, which says nothing about the formula."""
    out = {"type": m["type"], **distribution(m, [metrics.value(r, m, judge.env) for r in rows])}
    needs = {p for p in metrics.producers(m, judge.env.by_name) if p}
    if needs:
        reaching = [r for r in rows if all(reached(r.stage, p, judge.steps) for p in needs if p in judge.steps)]
        out["reaching_inputs"] = {"needs": sorted(needs),
                                  **distribution(m, [metrics.value(r, m, judge.env) for r in reaching])}
    return out


# ─── Feature 6: labels and calibration ────────────────────────────

MIN_CALIBRATION_LABELS = 30


def tag_suggestions(hunt) -> list[str]:
    out = ["not_relevant", "too_expensive", "wrong_area", "duplicate", "bad_photos", "scam"]
    for m in metrics.of(hunt):
        rule = m["pass"] or {}
        if m["type"] == "bool" and "is" in rule:
            out.append(("no_" if rule["is"] else "") + m["name"])
        elif "max" in rule:
            out.append(f"{m['name']}_too_high")
        elif "min" in rule:
            out.append(f"{m['name']}_too_low")
        elif m["ask"] and m["type"] == "text":
            out.append(f"bad_{m['name']}")
    return list(dict.fromkeys(t for t in out if t != "no_in_areas"))


def add_label(session, hunt, listing_id: int, label: str, reason=None, tags=None, user_id=None,
              source="app", judgement_id=None) -> dict:
    if label not in LABELS:
        raise AnalyticsError("label must be good, bad or maybe")
    t = hunts.table(session.connection(), hunt.id)
    if t is None or session.execute(select(t.c.listing_id).where(t.c.listing_id == listing_id)).first() is None:
        raise AnalyticsError(f"Listing {listing_id} is not in hunt {hunt.id}")
    if judgement_id is None:
        judgement_id = (latest_judgements(session, hunt.id, [listing_id]).get(listing_id) or {}).get("id")
    tags = [str(x).strip().lower().replace(" ", "_") for x in tags or [] if str(x).strip()][:10]
    row = EvaluationLabel(hunt_id=hunt.id, listing_id=listing_id, judgement_id=judgement_id, label=label,
                          reason=(reason or "").strip() or None, tags=tags or None, user_id=user_id,
                          source=source, at=utc_now())
    session.add(row)
    session.commit()
    suggestion = suggest_threshold(session, hunt)
    return {"label_id": row.id, "hunt_id": hunt.id, "listing_id": listing_id, "evaluation_id": judgement_id,
            "label": label, "reason": row.reason, "tags": tags, "calibration_suggestion": suggestion}


def list_labels(session, hunt, since=None) -> dict:
    labels = latest_labels(session, hunt.id, since)
    t = hunts.table(session.connection(), hunt.id)
    info = {}
    for chunk in _chunks(labels):
        for r in session.execute(select(t.c.listing_id, t.c.state, t.c.unpassed_at, t.c.rank, L.c.title)
                                 .join_from(t, L, L.c.id == t.c.listing_id).where(t.c.listing_id.in_(chunk))).mappings():
            info[r["listing_id"]] = r
    rows = [{"listing_id": lid, "evaluation_id": lab["evaluation_id"], "label": lab["label"], "reason": lab["reason"],
             "tags": lab["tags"], "at": lab["at"].isoformat(timespec="seconds"), "user_id": lab["user_id"],
             "source": lab["source"], "title": (info.get(lid) or {}).get("title"),
             "alerted": is_alert(dict(info[lid])) if lid in info else None, "rank": (info.get(lid) or {}).get("rank")}
            for lid, lab in sorted(labels.items(), key=lambda kv: kv[1]["at"], reverse=True)]
    alerted = [r for r in rows if r["alerted"]]
    good, bad = sum(r["label"] == "good" for r in alerted), sum(r["label"] == "bad" for r in alerted)
    return {"count": len(rows), "labels": rows[:MAX_ROWS],
            "precision": round(good / (good + bad), 3) if good + bad else None,
            "missed": sum(1 for r in rows if r["label"] == "good" and r["alerted"] is False),
            "tags": dict(Counter(tag for r in rows for tag in r["tags"]).most_common()),
            "suggested_tags": tag_suggestions(hunt),
            "calibration": (hunt.config or {}).get("calibration")}


def best_threshold(pairs: list[tuple[float, bool]]) -> dict | None:
    """The rank threshold that best separates good (True) from bad: most
    labels on the right side; ties go to the higher (fewer alerts)."""
    if len(pairs) < MIN_CALIBRATION_LABELS or len({g for _, g in pairs}) < 2:
        return None
    ranks = sorted({r for r, _ in pairs})
    candidates = [ranks[0] - 1] + [(a + b) / 2 for a, b in zip(ranks, ranks[1:])] + [ranks[-1] + 1]
    best = max(candidates, key=lambda c: (sum((r >= c) == g for r, g in pairs), c))
    above = [g for r, g in pairs if r >= best]
    return {"threshold": round(best, 1), "labels": len(pairs),
            "accuracy": round(sum((r >= best) == g for r, g in pairs) / len(pairs), 3),
            "precision": round(sum(above) / len(above), 3) if above else None,
            "recall": round(sum(above) / sum(g for _, g in pairs), 3)}


def suggest_threshold(session, hunt) -> dict | None:
    """Store the calibrated suggestion in `config.calibration.suggested`
    (never applied by itself) and return it."""
    labels = latest_labels(session, hunt.id)
    t = hunts.table(session.connection(), hunt.id)
    ranks = {}
    for chunk in _chunks(labels):
        ranks.update(dict(session.execute(select(t.c.listing_id, t.c.rank).where(t.c.listing_id.in_(chunk))).all()))
    pairs = [(ranks[i], lab["label"] == "good") for i, lab in labels.items()
             if lab["label"] in ("good", "bad") and ranks.get(i) is not None]
    found = best_threshold(pairs)
    stored = dict(hunt.config or {})
    calibration = dict(stored.get("calibration") or {})
    if found is None:
        return {"labels": len(pairs), "needed": MIN_CALIBRATION_LABELS}
    calibration["suggested"] = {**found, "current": decide.threshold(hunt),
                                "at": utc_now().isoformat(timespec="seconds"),
                                "apply_with": {"decide": {"min_rank": found["threshold"]}}}
    stored["calibration"] = calibration
    hunt.config = stored
    session.commit()
    return calibration["suggested"]


# ─── Feature 7: get_term_stats ────────────────────────────────────

TERM_SORTS = ("alerts", "hits", "new_listings", "weight")


def term_stats(session, hunt, since=None, sort: str = "alerts", limit: int = 50) -> dict:
    from dealcourier.scheduler import term_scoring

    if sort not in TERM_SORTS:
        raise AnalyticsError(f"sort must be one of {', '.join(TERM_SORTS)}")
    since = since or utc_now() - timedelta(days=30)
    limit = min(max(int(limit or 50), 1), MAX_ROWS)
    gens = config.generators(hunt)
    by_areas = "areas" in gens and "terms" not in gens
    rows = load(session, hunt, since)
    judge = Judge.of(hunt)
    labels = {r.id: r.label for r in rows}
    if by_areas:
        key = lambda r: registry.FUNCTION_BY_NAME["area_label"].impl(r, judge.env)
        queries = [a.label for a in config.Criteria.from_item(hunt).areas]
    else:
        key = lambda r: r.search_term
        queries = list(hunt.cached_search_terms or [])
    log = {q: (n, f, nw, last) for q, n, f, nw, last in session.execute(
        select(ActionLog.query, func.count(), func.sum(ActionLog.found), func.sum(ActionLog.new),
               func.max(ActionLog.at)).where(ActionLog.hunt_id == hunt.id, ActionLog.at >= since,
                                             ActionLog.action.in_(("text", "area"))).group_by(ActionLog.query))}
    per = defaultdict(lambda: {"matched": 0, "passing_gates": 0, "alerts": 0, "good_labels": 0})
    for r in rows:
        p = per[key(r)]
        p["matched"] += 1
        p["passing_gates"] += int(r.alerted or (r.rejected_by == "decide" and (r.reject_reason or "").startswith("rank")))
        p["alerts"] += int(r.alerted)
        p["good_labels"] += int(labels.get(r.id) == "good")
    stats_rows = defaultdict(list)
    for s in session.scalars(select(SearchTermStat).where(SearchTermStat.search_item_id == hunt.id)):
        stats_rows[s.term].append(s)
    tune = term_scoring.tuning(hunt)
    kinds = (hunt.config or {}).get("term_kinds") or {}
    out = []
    for q in list(dict.fromkeys(queries + list(stats_rows) + [k for k in log if k] + [k for k in per if k])):
        n, found_, new, last = log.get(q, (0, 0, 0, None))
        st = stats_rows.get(q, [])
        observed = sum(s.observations or 0 for s in st)
        entry = {"query": q, "kind": "area" if by_areas else ("name" if q == hunt.name else kinds.get(q, "unknown")),
                 "weight": round(max((term_scoring.score(s, tune) for s in st), default=tune.optimistic_score), 3)
                 if not by_areas else None,
                 "times_searched": int(n) if by_areas or not st else max(int(n), observed),
                 "hits": int(found_ or 0), "new_listings": int(new or 0), **per.get(q, {
                     "matched": 0, "passing_gates": 0, "alerts": 0, "good_labels": 0}),
                 "relevant_lifetime": sum(s.total_relevant or 0 for s in st) if st else None,
                 "last_searched": (last or max((s.last_used_at for s in st if s.last_used_at), default=None)),
                 "retired": q not in queries}
        entry["last_searched"] = entry["last_searched"].isoformat(timespec="seconds") if entry["last_searched"] else None
        out.append(entry)
    keyname = {"alerts": "alerts", "hits": "hits", "new_listings": "new_listings", "weight": "weight"}[sort]
    out.sort(key=lambda e: (e[keyname] is None, -(e[keyname] or 0), e["query"]))
    alerts = sum(e["alerts"] for e in out)
    top10 = sum(e["alerts"] for e in sorted(out, key=lambda e: -e["alerts"])[:10])
    return {"hunt_id": hunt.id, "by": "area" if by_areas else "term", "since": since.isoformat(timespec="seconds"),
            "totals": {"queries": len(out), "active": sum(not e["retired"] for e in out),
                       "retired": sum(e["retired"] for e in out), "times_searched": sum(e["times_searched"] for e in out),
                       "hits": sum(e["hits"] for e in out), "new_listings": sum(e["new_listings"] for e in out),
                       "alerts": alerts, "top10_alert_share": round(top10 / alerts, 3) if alerts else None,
                       "unattributed_alerts": sum(r.alerted for r in rows if not key(r))},
            "tuning": {"term_decay": tune.decay, "term_min_observations": tune.min_observations},
            "rows": out[:limit]}
