"""Metrics: what a hunt knows, asks or requires about each listing (docs/metrics-spec.md).

A metric is a formula over what is known of a listing, a question the model
answers (what markers were), or a 0-100 score the judge gives (what ratings
were). Any of them may gate: a listing whose value misses the metric's `pass`
is rejected or failed, as early in the pipeline as its inputs allow. They live
in `SearchItem.config["metrics"]`; a hunt stored before them is read through
`from_legacy`, so its markers, ratings and threshold fields still judge it.

Formulas are parsed with `ast` and walked by hand against a whitelist, never
evaluated by Python: a hunt's configuration is user input. A formula whose
inputs are missing has no value (None), shown as "—".
"""

import ast
import json
import math
import operator
import re
from functools import lru_cache

from dealcourier.db import hunts
from dealcourier.pipeline import registry

TYPES = ("number", "bool", "choice", "text", "score")
SOURCES = ("listing", "alert", "text", "photos")
# The marker type each asked metric is put to the model as (pipeline/ai).
MARKER_TYPE = {"bool": "yes/no", "number": "number", "choice": "choice", "text": "text"}
COLUMN_TYPE = {"number": "float", "bool": "bool", "choice": "str", "text": "text"}
# How it looks, not how it judges: left out of the pipeline version.
DISPLAY_KEYS = ("label", "pin", "unit", "decimals", "better", "good", "bad", "reason")
# The gates' components, in pipeline order (pipeline/rules, pipeline/decide).
STAGES = ("rules", "location_rules", "marker_rules", "decide")
# What a hunt without components runs (an item's preset).
DEFAULT_STEPS = ("geocode", "rules", "ai_extract", "marker_rules", "ai_judge", "decide", "route")
OEV = ("A", "B", "C", "D")
MAX_FORMULA = 400
LITERALS = {"true": True, "false": False, "none": None, "null": None}
UNKNOWN = object()


class MetricError(ValueError):
    pass


# ─── Formulas ────────────────────────────────────────────────────────

_number = registry.number


def _pow(a, b):
    return a ** b if abs(b) <= 16 and abs(a) < 1e9 else None


BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
          ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
          ast.Pow: _pow}
COMPARE = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt, ast.LtE: operator.le,
           ast.Gt: operator.gt, ast.GtE: operator.ge,
           ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}


# Functions: (item, env, *args) -> value, declared in pipeline/registry with
# what they read (`FUNCTION_INPUTS`, for staging).
FUNCTIONS = {e.name: e.impl for e in registry.FUNCTIONS}
FUNCTION_INPUTS = {e.name: set(e.inputs) for e in registry.FUNCTIONS if e.inputs}
ARITY = {e.name: e.arity for e in registry.FUNCTIONS}
NODES = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Constant,
         ast.Name, ast.Load, ast.Call, ast.List, ast.Tuple, ast.And, ast.Or, ast.Not, ast.USub,
         ast.UAdd, *BINARY, *COMPARE)


@lru_cache(maxsize=1024)
def parse(formula: str) -> ast.Expression:
    """The checked tree of a formula; MetricError says what is wrong with it."""
    if not isinstance(formula, str) or not formula.strip():
        raise MetricError("empty formula")
    if len(formula) > MAX_FORMULA:
        raise MetricError(f"formula longer than {MAX_FORMULA} characters")
    try:
        tree = ast.parse(formula.strip(), mode="eval")
    except SyntaxError as e:
        raise MetricError(f"cannot read the formula: {e.msg}") from None
    for node in ast.walk(tree):
        if not isinstance(node, NODES):
            raise MetricError(f"'{type(node).__name__}' is not allowed in a formula")
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float, str, bool, type(None))):
            raise MetricError("only numbers, text, true/false and None are allowed as values")
        if isinstance(node, ast.Name) and node.id.startswith("_"):
            raise MetricError(f"unknown name {node.id}")
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else None
            if name not in FUNCTIONS or node.keywords:
                raise MetricError(f"unknown function {name or '?'}; known: {', '.join(sorted(FUNCTIONS))}")
            low, high = ARITY[name]
            if not low <= len(node.args) <= high:
                raise MetricError(f"{name}() takes {low}" + (f" to {high}" if high != low else "")
                                  + " argument" + ("s" if high != 1 else ""))
    return tree


@lru_cache(maxsize=1024)
def inputs(formula: str) -> frozenset[str]:
    """The names a formula reads, functions' inputs included."""
    tree, out = parse(formula), set()
    called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            out |= FUNCTION_INPUTS.get(node.func.id, set())
        elif isinstance(node, ast.Name) and id(node) not in called and node.id not in LITERALS:
            out.add(node.id)
    return frozenset(out)


def _read(item, name):
    try:
        return getattr(item, name)
    except AttributeError:
        return None


def _eval(node, item, env):
    if isinstance(node, ast.Expression):
        return _eval(node.body, item, env)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id.lower() in LITERALS:
            return LITERALS[node.id.lower()]
        return env.read(item, node.id) if isinstance(env, Env) else _read(item, node.id)
    if isinstance(node, (ast.List, ast.Tuple)):
        return tuple(_eval(e, item, env) for e in node.elts)
    if isinstance(node, ast.BinOp):
        a, b = _number(_eval(node.left, item, env)), _number(_eval(node.right, item, env))
        if a is None or b is None:
            return None
        try:
            out = BINARY[type(node.op)](a, b)
        except (ZeroDivisionError, OverflowError, ValueError):
            return None
        return out if out is None or math.isfinite(out) else None
    if isinstance(node, ast.UnaryOp):
        value = _eval(node.operand, item, env)
        if value is None:
            return None
        if isinstance(node.op, ast.Not):
            return not value
        number = _number(value)
        return None if number is None else -number if isinstance(node.op, ast.USub) else number
    if isinstance(node, ast.BoolOp):
        # Three-valued: unknown only when the known values cannot decide it.
        values = [_eval(v, item, env) for v in node.values]
        decisive = isinstance(node.op, ast.Or)
        if any(v is not None and bool(v) is decisive for v in values):
            return decisive
        return None if any(v is None for v in values) else not decisive
    if isinstance(node, ast.Compare):
        left = _eval(node.left, item, env)
        for op, right_node in zip(node.ops, node.comparators):
            right = _eval(right_node, item, env)
            if left is None or right is None:
                return None
            if not isinstance(op, (ast.In, ast.NotIn, ast.Eq, ast.NotEq)):
                a, b = _number(left), _number(right)
                if a is None or b is None:
                    return None
                left, right = a, b
            elif isinstance(op, (ast.In, ast.NotIn)) and not isinstance(right, (tuple, str)):
                return None
            try:
                if not COMPARE[type(op)](left, right):
                    return False
            except TypeError:
                return None
            left = right
        return True
    if isinstance(node, ast.IfExp):
        test = _eval(node.test, item, env)
        if test is None:
            return None
        return _eval(node.body if test else node.orelse, item, env)
    if isinstance(node, ast.Call):
        return FUNCTIONS[node.func.id](item, env, *(_eval(a, item, env) for a in node.args))
    return None


def evaluate(formula: str, item, env) -> object:
    try:
        return _eval(parse(formula), item, env)
    except MetricError:
        return None
    except RecursionError:
        return None


class Env:
    """What formulas need besides the listing: the hunt's place criteria, and
    its metrics, so a formula (or a where-filter) can name another metric:
    `overall` reads the judge's score, `price_per_m2` computes that formula."""

    def __init__(self, criteria=None, metrics: list[dict] | None = None):
        self.criteria = criteria
        self.by_name = {m["name"]: m for m in metrics or []}
        self._busy: set[str] = set()

    @classmethod
    def of(cls, hunt) -> "Env":
        from dealcourier.pipeline.config import Criteria

        return cls(Criteria.from_item(hunt) if getattr(hunt, "property_criteria", None) else None, of(hunt))

    def read(self, item, name: str):
        m = self.by_name.get(name)
        if m is None or not (m["type"] == "score" or (m["formula"] and not is_alias(m))):
            return _read(item, name)
        if name in self._busy:      # a cycle stored before validation caught them
            return None
        self._busy.add(name)
        try:
            return value(item, m, self)
        finally:
            self._busy.discard(name)


# ─── The metric ─────────────────────────────────────────────────────

def _num(value) -> float | None:
    return None if value is None or value == "" or isinstance(value, bool) else _number(value)


def humanize(name: str) -> str:
    text = name.replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def reserved() -> set[str]:
    """Names a stored metric must not take: they are columns or fields already."""
    from dealcourier import pipeline
    from dealcourier.db.models import Listing

    return (set(hunts.COLUMNS) | {c.name for c in Listing.__table__.c}
            | {c for s in pipeline.REGISTRY.values() for c in s.produces} | {"geo_report", "listing_id"})


def normalize(raw, strict: bool = False) -> dict | None:
    """A metric as everything reads it, or None for junk (MetricError when strict)."""
    def bad(message):
        if strict:
            raise MetricError(message)
        return None

    if not isinstance(raw, dict):
        return bad("a metric must be an object")
    name = str(raw.get("name") or "").strip()
    if not name.isidentifier() or name.startswith("_") or name.startswith("rating_"):
        return bad(f"'{name}' is not a usable name: letters, digits and _, not starting with rating_")
    kind = raw.get("type") or ("score" if raw.get("weight") is not None and not raw.get("formula") else "number")
    kind = {"yes/no": "bool", "rating": "score"}.get(kind, kind)
    if kind not in TYPES:
        return bad(f"{name}: type must be one of {', '.join(TYPES)}")
    if strict:
        mismatch = _mismatch(name, kind, raw)
        if mismatch:
            return bad(mismatch)
    formula = str(raw.get("formula") or "").strip() or None
    ask = str(raw.get("ask") or raw.get("question") or "").strip() or None
    if kind == "score":
        formula = None
    elif formula and ask:
        return bad(f"{name}: a metric is either a formula or a question, not both")
    elif not formula and not ask:
        return bad(f"{name}: give a formula or a question for the AI")
    if formula:
        try:
            parse(formula)
        except MetricError as e:
            return bad(f"{name}: {e}")
    m = {"name": name, "label": str(raw.get("label") or "").strip() or humanize(name), "type": kind,
         "formula": formula, "ask": ask, "sources": [], "choices": [], "pass": None,
         "if_unknown": "fail" if raw.get("if_unknown") == "fail" else "pass", "weight": None,
         "pin": bool(raw.get("pin")), "unit": str(raw.get("unit") or "").strip() or None,
         "decimals": None, "better": raw.get("better") if raw.get("better") in ("lower", "higher") else None,
         "good": _num(raw.get("good")), "bad": _num(raw.get("bad")),
         # What a failed yes/no gate says ("auction only"); else it is worded from the label.
         "reason": str(raw.get("reason") or "").strip() or None}
    if ask and kind != "score":
        m["sources"] = [s for s in SOURCES if s in (raw.get("sources") or ["text"])] or ["text"]
    if kind == "choice":
        m["choices"] = [str(c).strip() for c in raw.get("choices") or [] if str(c).strip()]
        if ask and not m["choices"]:
            return bad(f"{name}: a choice question needs its choices")
    if kind == "score":
        weight = _num(raw.get("weight"))
        m["weight"] = 1.0 if weight is None else max(weight, 0.0)
        m["ask"] = ask or m["label"]
    decimals = _num(raw.get("decimals"))
    m["decimals"] = None if decimals is None else int(min(max(decimals, 0), 6))
    given = raw.get("pass") if isinstance(raw.get("pass"), dict) else {}
    if kind in ("number", "score"):
        bounds = {k: _num(given.get(k)) for k in ("min", "max")}
        m["pass"] = {k: v for k, v in bounds.items() if v is not None} or None
    elif kind == "bool" and isinstance(given.get("is"), bool):
        m["pass"] = {"is": given["is"]}
    elif kind in ("choice", "text") and isinstance(given.get("in"), list) and given["in"]:
        m["pass"] = {"in": [str(v) for v in given["in"]]}
    if m["pass"] is None:
        m["if_unknown"] = "pass"
    return m


PASS_SHAPES = {"number": ({"min", "max"}, '{"min": 1.5, "max": 4}'),
               "score": ({"min", "max"}, '{"min": 60}'), "bool": ({"is"}, '{"is": true}'),
               "choice": ({"in"}, '{"in": ["A", "B"]}'), "text": ({"in"}, '{"in": ["parquet"]}')}


def _mismatch(name: str, kind: str, raw: dict) -> str | None:
    """A field that does not belong to the metric's type: said, not dropped."""
    if raw.get("choices") and kind != "choice":
        return f'{name}: choices are only for type "choice", not {kind}; set "type": "choice" or drop them'
    if raw.get("weight") is not None and kind != "score":
        return (f'{name}: weight is only for type "score" (its weight in the rank), not {kind}; '
                'drop it, or make it {"type": "score", "ask": "<rubric>", "weight": 1}')
    given = raw.get("pass")
    if given in (None, {}):
        return None
    keys, example = PASS_SHAPES[kind]
    if not isinstance(given, dict) or not set(given) <= keys:
        return f"{name}: a {kind} metric's pass is {example}, not {json.dumps(given, default=str)}"
    if kind == "bool" and not isinstance(given["is"], bool):
        return f"{name}: pass.is must be true or false, e.g. {example}"
    if kind in ("number", "score") and any(_num(v) is None for v in given.values()):
        return f"{name}: pass bounds must be numbers, e.g. {example}"
    if kind in ("choice", "text") and not (isinstance(given["in"], list) and given["in"]):
        return f"{name}: pass.in must be a non-empty list, e.g. {example}"
    return None


def is_alias(m: dict) -> bool:
    """`price` = `price`: the metric is a field the listing already has."""
    return m["formula"] is not None and m["formula"] == m["name"]


def column(m: dict) -> str | None:
    """The hunt column a metric's value is kept in, None for a listing fact
    or a field read as it is."""
    if m["type"] == "score":
        return f"rating_{m['name']}"
    if m["formula"]:
        return None if is_alias(m) else m["name"]
    return None if "listing" in m["sources"] else m["name"]


def stored(m: dict) -> bool:
    """A formula's value written to the hunt's table, to sort and filter by."""
    return m["formula"] is not None and not is_alias(m)


def validate(raw_list, strict: bool = True) -> list[dict]:
    """A whole list as the user gave it: every metric clean, names unique and
    not taking a column something else writes. MetricError otherwise, or,
    not strict, what is wrong is dropped (a drafted hunt's stray metric)."""
    if not isinstance(raw_list, list):
        raise MetricError("metrics must be a list")
    taken, out = reserved(), []
    for raw in raw_list:
        try:
            m = normalize(raw, strict=True)
            if any(x["name"] == m["name"] for x in out):
                raise MetricError(f"each metric needs its own name: {m['name']}")
            if (stored(m) or (m["ask"] and m["type"] != "score" and "listing" not in m["sources"])) \
                    and m["name"] in taken:
                raise MetricError(f"{m['name']}: the name is already a field; name it differently "
                                  f"(or make it a formula of exactly '{m['name']}' to show that field)")
        except MetricError:
            if strict:
                raise
            continue
        out.append(m)
    return out


def of(hunt) -> list[dict]:
    """The hunt's metrics, stored or read from its v3 configuration."""
    config = getattr(hunt, "config", None) or {}
    if "metrics" in config:
        return [m for m in map(normalize, config["metrics"] or []) if m]
    return from_legacy(hunt)


def judged(metrics: list[dict]) -> list[dict]:
    """What of the metrics judges a listing: everything but how it looks."""
    return [{k: v for k, v in m.items() if k not in DISPLAY_KEYS} for m in metrics]


# ─── Values and gates ───────────────────────────────────────────────

def coerce(m: dict, value):
    if value is None or value == "":
        return None
    if m["type"] in ("number", "score"):
        number = _number(value)
        return None if number is None else number
    if m["type"] == "bool":
        if isinstance(value, str):
            return {"true": True, "yes": True, "false": False, "no": False}.get(value.lower())
        return bool(value)
    if isinstance(value, (list, tuple)):
        value = ", ".join(map(str, value))
    return str(value)


def value(item, m: dict, env: Env):
    if m["type"] == "score":
        return coerce(m, _read(item, f"rating_{m['name']}"))
    if m["formula"]:
        return coerce(m, evaluate(m["formula"], item, env))
    return coerce(m, _read(item, m["name"]))


def _show(m: dict, number) -> str:
    if m["decimals"] is not None:
        text = f"{number:.{m['decimals']}f}"
    else:
        text = f"{round(number, 2):g}" if abs(number) < 1e6 else f"{number:.0f}"
    unit = m["unit"]
    return text if not unit or unit == "money" else text + ("" if unit in ("×", "%") else " ") + unit


def check(m: dict, found) -> str | None | object:
    """Why the value fails the metric's gate, None when it passes (or there
    is no gate), UNKNOWN when there is no value to tell."""
    rule = m["pass"]
    if not rule:
        return None
    if found is None:
        return UNKNOWN
    if m["type"] in ("number", "score"):
        if "min" in rule and found < rule["min"]:
            return f"{m['label']} {_show(m, found)} below {_show(m, rule['min'])}"
        if "max" in rule and found > rule["max"]:
            return f"{m['label']} {_show(m, found)} above {_show(m, rule['max'])}"
        return None
    if m["type"] == "bool":
        if found is rule["is"]:
            return None
        if m["reason"]:
            return m["reason"]
        if m["ask"] and rule["is"]:
            return f"no: {m['ask']}"
        return f"{m['label']}: {'yes' if found else 'no'}"
    if found.lower() not in [v.lower() for v in rule["in"]]:
        return f"{m['label']} {found} not in {', '.join(rule['in'])}"
    return None


def producers(m: dict, by: dict | None = None, seen: frozenset = frozenset()) -> set[str]:
    """The components that may fill what the metric reads ("" = known from
    the start, the listing's own data); through the metrics it names, when
    `by` (name -> metric) is given."""
    from dealcourier import pipeline

    if m["type"] == "score":
        return {"ai_judge"}
    if m["ask"]:
        out = {"ai_extract"} if {"alert", "text"} & set(m["sources"]) else set()
        out |= {"photo_markers"} if "photos" in m["sources"] else set()
        return out | ({""} if "listing" in m["sources"] else set())
    out = set()
    for name in inputs(m["formula"]):
        ref = (by or {}).get(name)
        if ref is not None and ref is not m and not is_alias(ref) and name not in seen:
            out |= producers(ref, by, seen | {m["name"]})
            continue
        found = {s.name for s in pipeline.REGISTRY.values() if name in s.produces}
        if name.endswith("_min") or name == "commutes":
            found.add("travel")
        if name == "geo_report":
            found.add("travel")
        if name == "rating_overall" or name.startswith("rating_"):
            found.add("ai_judge")
        out |= found or {""}
    return out or {""}


def asked_producers(metrics: list[dict]) -> dict[str, set[str]]:
    """Asked metrics fill the names formulas read: rooms read from the text
    is the same `rooms` a formula divides by."""
    return {m["name"]: producers(m) for m in metrics if m["ask"] and m["type"] != "score"}


def plan(metrics: list[dict], steps: list[str]) -> dict[str, list[tuple[dict, bool]]]:
    """stage -> [(metric, last chance)]: each gate from the first stage at
    which its value can be known to the first after which nothing can change
    it. Unknown fails (if_unknown) only at the last."""
    stages = [(i, s) for i, s in enumerate(steps) if s in STAGES]
    out: dict[str, list] = {s: [] for _, s in stages}
    if not stages:
        return out
    asked = asked_producers(metrics)
    by = {m["name"]: m for m in metrics}
    for m in metrics:
        if not m["pass"]:
            continue
        found = producers(m, by)
        if m["formula"]:
            for name in inputs(m["formula"]):
                found |= asked.get(name, set())
        at = sorted({steps.index(p) if p in steps else -1 for p in found if p != ""} | (
            {-1} if "" in found else set()))
        first = next((i for i, _ in stages if i > at[0]), stages[-1][0])
        # A component the gate's own stage runs (decide computes the rank
        # before its gates) counts as before it.
        last = next((i for i, _ in stages if i > at[-1] or (i == at[-1] and steps[i] == "decide")),
                    stages[-1][0])
        first = min(first, last)
        for i, s in stages:
            if first <= i <= last:
                out[s].append((m, i == last))
    return out


def gate(item, m: dict, last: bool, env: Env) -> str | None:
    reason = check(m, value(item, m, env))
    if reason is UNKNOWN:
        return f"{m['label']} unknown" if last and m["if_unknown"] == "fail" else None
    if reason and m["formula"] in EXPLAIN:
        return EXPLAIN[m["formula"]](item) or reason
    return reason


def _over_limit(item) -> str | None:
    for c in (_read(item, "geo_report") or {}).get("commutes") or []:
        limit, minutes = c.get("max_minutes"), c.get("minutes")
        if limit is not None and minutes is not None and minutes > limit:
            return f"{c.get('label')} {minutes:.0f} min, limit {limit:.0f}"
    return None


# Gates whose failure says more than their label can.
EXPLAIN = {"is_relevant": lambda item: f"not what is hunted: {_read(item, 'relevance_reason') or 'irrelevant'}",
           "commutes_ok()": _over_limit}


def fill(item, metrics: list[dict], env: Env) -> None:
    """Write the stored formulas' values into the item's columns."""
    row = getattr(item, "_row", None)
    for m in metrics:
        if stored(m) and (row is None or m["name"] in row):
            try:
                setattr(item, m["name"], value(item, m, env))
            except AttributeError:
                pass


def columns(metrics: list[dict]) -> dict[str, str]:
    return {m["name"]: COLUMN_TYPE[m["type"]] for m in metrics if stored(m)}


def recompute(session, hunt) -> int:
    """Every listing's stored formula values again (a formula changed): no
    AI, no state change. Returns how many rows were written."""
    from sqlalchemy import bindparam, select, update

    from dealcourier import pipeline
    from dealcourier.db.models import Listing

    metrics = [m for m in of(hunt) if stored(m)]
    if not metrics:
        return 0
    pipeline.context(session, hunt.id)    # adds the columns
    t = hunts.table(session.connection(), hunt.id)
    env = Env.of(hunt)
    L = Listing.__table__
    listings = {r["id"]: dict(r) for r in session.execute(
        select(L).where(L.c.id.in_(select(t.c.listing_id)))).mappings()}
    params = []
    for row in session.execute(select(t)).mappings():
        listing = listings.get(row["listing_id"])
        if listing is None:
            continue
        item = hunts.Item(None, hunt.id, listing, {k: v for k, v in row.items() if k != "listing_id"})
        params.append({"lid": row["listing_id"], **{f"v_{m['name']}": value(item, m, env) for m in metrics}})
    if params:
        session.execute(update(t).where(t.c.listing_id == bindparam("lid")).values(
            {m["name"]: bindparam(f"v_{m['name']}") for m in metrics}), params)
    session.commit()
    return len(params)


def card(item, hunt) -> list[dict]:
    """The metrics of one listing as the detail view shows them."""
    env = Env.of(hunt)
    answers = getattr(item, "filter_results", None) or {}
    out = []
    for m in of(hunt):
        found = value(item, m, env)
        verdict = check(m, found)
        out.append({**{k: m[k] for k in ("name", "label", "type", "pin", "unit", "decimals", "better",
                                         "good", "bad", "weight", "pass", "if_unknown")},
                    "source": "score" if m["type"] == "score" else "formula" if m["formula"] else "ask",
                    "question": m["ask"], "value": found,
                    "gate": None if not m["pass"] else "unknown" if verdict is UNKNOWN
                    else "fail" if verdict else "pass",
                    # The model's own words for its answer.
                    "why": (answers.get(m["name"]) or {}).get("reason")})
    return out


# ─── Hunts stored before metrics ───────────────────────────────────

def _bounds(low, high) -> dict | None:
    rule = {k: v for k, v in (("min", low), ("max", high)) if v is not None}
    return rule or None


def from_markers(markers) -> list[dict]:
    """v3 markers as asked metrics; a required yes/no gates on yes."""
    out = []
    for raw in markers or []:
        if not isinstance(raw, dict) or not raw.get("question"):
            continue
        kind = {"yes/no": "bool"}.get(raw.get("type"), raw.get("type"))
        m = normalize({"name": raw.get("name"), "type": kind, "ask": raw["question"],
                       "sources": raw.get("sources") or ["text"], "choices": raw.get("choices"),
                       "unit": {"living_area_m2": "m²"}.get(raw.get("name")),
                       "pass": {"is": True} if raw.get("require") and kind == "bool" else None})
        if m:
            out.append(m)
    return out


def from_ratings(ratings) -> list[dict]:
    """v3 ratings as scores; `overall` is one, weighted 1 unless a
    `{"name": "overall", "weight": w}` entry says otherwise."""
    given = {r.get("name"): r for r in ratings or [] if isinstance(r, dict)}
    weight = _num((given.get("overall") or {}).get("weight"))
    out = [normalize({"name": "overall", "type": "score", "ask": "overall",
                      "weight": 1.0 if weight is None else weight})]
    for r in ratings or []:
        if isinstance(r, dict) and str(r.get("name") or "").isidentifier() and r["name"] != "overall":
            m = normalize({"name": r["name"], "type": "score", "ask": r.get("question") or r["name"],
                           "weight": r.get("weight")})
            if m:
                out.append(m)
    return out


def _set(metrics: list[dict], raw: dict) -> None:
    """Add a metric, or merge into the one of that name (a marker that also gates)."""
    m = normalize(raw)
    old = next((x for x in metrics if x["name"] == m["name"]), None)
    if old is None:
        metrics.append(m)
        return
    if m["pass"]:
        old["pass"], old["if_unknown"] = m["pass"], m["if_unknown"]
    old.update({k: m[k] for k in ("pin", "unit", "better", "reason") if raw.get(k) is not None})


def from_legacy(hunt) -> list[dict]:
    """The metrics a v3 hunt's markers, ratings, place criteria and threshold
    fields amount to."""
    from dealcourier.pipeline.config import Criteria, components, generators

    config = getattr(hunt, "config", None) or {}
    steps = components(hunt) or list(DEFAULT_STEPS)
    criteria = getattr(hunt, "property_criteria", None)
    c = Criteria.from_dict(criteria) if criteria is not None else None
    field = lambda key, default=None: getattr(hunt, key, default)
    out = from_markers(config.get("markers"))
    if "areas" in generators(hunt) and c is not None:
        _set(out, {"name": "price", "formula": "price", "unit": "money", "pass": _bounds(c.price_min, c.price_max)})
        _set(out, {"name": "price_per_m2", "label": "Price per m²", "formula": "price / living_area_m2",
                   "unit": "per m²", "decimals": 1, "better": "lower", "pin": True})
        _set(out, {"name": "priced", "label": "Has a price", "type": "bool", "formula": "price > 0",
                   "pass": {"is": True}, "if_unknown": "fail",
                   "reason": "free or no price"})
        for name, low, high in (("rooms", c.rooms_min, c.rooms_max), ("living_area_m2", c.area_min, c.area_max)):
            _set(out, {"name": name, "formula": name, "unit": "m²" if name != "rooms" else None,
                       "pass": _bounds(low, high)})
        if c.exclude_temporary:
            _set(out, {"name": "permanent", "label": "Permanent let", "type": "bool",
                       "formula": "not temporary()", "pass": {"is": True}, "reason": "temporary / sublet"})
        if c.exclude_furnished:
            _set(out, {"name": "is_furnished", "label": "Furnished", "type": "bool", "formula": "is_furnished",
                       "pass": {"is": False}, "reason": "furnished"})
        _set(out, {"name": "in_areas", "label": "In a search area", "type": "bool", "formula": "in_areas()",
                   "pass": {"is": True}, "reason": "outside every search area"})
        if "location_report" in steps:
            _set(out, {"name": "road_noise", "label": "Road noise", "formula": 'report("road_noise_db")',
                       "unit": "dB", "decimals": 0, "better": "lower",
                       "pass": _bounds(None, c.max_road_noise_db)})
            _set(out, {"name": "transit", "label": "Transit class", "type": "choice", "formula": "transit_class()",
                       "choices": list(OEV) + ["none"],
                       "pass": {"in": list(OEV[:OEV.index(c.min_oev_class) + 1])} if c.min_oev_class else None})
        if "travel" in steps:
            _set(out, {"name": "commutes_ok", "label": "Commutes within limits", "type": "bool",
                       "formula": "commutes_ok()", "pass": {"is": True}})
        _set(out, {"name": "is_relevant", "label": "What is hunted", "type": "bool", "formula": "is_relevant",
                   "pass": {"is": True}})
    else:
        if not field("include_auctions", True):
            _set(out, {"name": "buyable", "label": "Buyable outright", "type": "bool", "formula": "buyable()",
                       "pass": {"is": True}, "reason": "auction only"})
        if not field("include_free"):
            _set(out, {"name": "priced", "label": "Has a price", "type": "bool", "formula": "price > 0",
                       "pass": {"is": True}, "if_unknown": "fail",
                   "reason": "free or no price"})
        _set(out, {"name": "price", "formula": "price", "unit": "money",
                   "pass": _bounds(field("min_price"), field("max_price"))})
        if field("max_distance_km"):
            _set(out, {"name": "distance_km", "label": "Distance", "formula": "distance_km", "unit": "km",
                       "decimals": 0, "better": "lower", "pass": {"max": field("max_distance_km")},
                       "if_unknown": "fail"})
        if "travel" in steps:
            _set(out, {"name": "commutes_ok", "label": "Commutes within limits", "type": "bool",
                       "formula": "commutes_ok()", "pass": {"is": True}})
        if config.get("preset") != "job":
            _set(out, {"name": "profit", "label": "Discount", "formula": "estimated_value - price",
                       "unit": "money", "better": "higher", "pin": True,
                       "pass": _bounds(field("min_profit"), None)})
    if config.get("preset") != "job":
        _set(out, {"name": "value_factor", "label": "Value factor", "formula": "value_factor", "unit": "×",
                   "decimals": 2, "better": "higher", "pass": _bounds(field("min_value_factor"), None)})
    return out + from_ratings(config.get("ratings"))


# The v3 fields that are metrics now: the hunt's own, and its place criteria's.
FIELDS = ("min_price", "max_price", "min_profit", "min_value_factor", "max_distance_km",
          "include_auctions", "include_free", "custom_filters")
CRITERIA = ("price_min", "price_max", "rooms_min", "rooms_max", "area_min", "area_max",
            "max_road_noise_db", "min_oev_class", "exclude_temporary", "exclude_furnished")


def apply_fields(metrics: list[dict], changes: dict, photos: bool = False) -> list[dict]:
    """v3 threshold fields (the MCP tools and drafts still give them, and
    place criteria may carry them) written into a hunt's metrics. `changes`
    holds only what was given; None clears a bound."""
    out = [dict(m) for m in metrics]

    def find(name):
        return next((m for m in out if m["name"] == name), None)

    def gate_on(name: str, rule: dict | None, **raw):
        found = find(name)
        if found is None:
            if rule is None:
                return
            found = normalize({"name": name, **raw})
            out.append(found)
        found["pass"] = rule
        found["if_unknown"] = raw.get("if_unknown", "pass") if rule else "pass"

    def bounds(name: str, low_key: str, high_key: str, **raw):
        if low_key not in changes and high_key not in changes:
            return
        old = (find(name) or {}).get("pass") or {}
        low = changes[low_key] if low_key in changes else old.get("min")
        high = changes[high_key] if high_key in changes else old.get("max")
        gate_on(name, _bounds(_num(low), _num(high)), **raw)

    bounds("price", "min_price", "max_price", formula="price", unit="money")
    bounds("price", "price_min", "price_max", formula="price", unit="money")
    bounds("rooms", "rooms_min", "rooms_max", formula="rooms")
    bounds("living_area_m2", "area_min", "area_max", label="Living area", formula="living_area_m2", unit="m²")
    bounds("road_noise", "_", "max_road_noise_db", label="Road noise", formula='report("road_noise_db")',
           unit="dB", decimals=0, better="lower")
    if "min_oev_class" in changes:
        oev = str(changes["min_oev_class"] or "").upper()
        gate_on("transit", {"in": list(OEV[:OEV.index(oev) + 1])} if oev in OEV else None,
                label="Transit class", type="choice", formula="transit_class()", choices=list(OEV) + ["none"])
    if "exclude_temporary" in changes:
        gate_on("permanent", {"is": True} if changes["exclude_temporary"] else None, label="Permanent let",
                type="bool", formula="not temporary()", reason="temporary / sublet")
    if "exclude_furnished" in changes:
        gate_on("is_furnished", {"is": False} if changes["exclude_furnished"] else None, label="Furnished",
                type="bool", formula="is_furnished", reason="furnished")
    if "min_profit" in changes:
        gate_on("profit", _bounds(_num(changes["min_profit"]), None), label="Discount",
                formula="estimated_value - price", unit="money", better="higher")
    if "min_value_factor" in changes:
        gate_on("value_factor", _bounds(_num(changes["min_value_factor"]), None), label="Value factor",
                formula="value_factor", unit="×", decimals=2, better="higher")
    if "max_distance_km" in changes:
        gate_on("distance_km", {"max": changes["max_distance_km"]} if changes["max_distance_km"] else None,
                label="Distance", formula="distance_km", unit="km", decimals=0, better="lower",
                if_unknown="fail")
    if "include_auctions" in changes:
        gate_on("buyable", None if changes["include_auctions"] is not False else {"is": True},
                label="Buyable outright", type="bool", formula="buyable()", reason="auction only")
    if "include_free" in changes:
        gate_on("priced", None if changes["include_free"] is not False else {"is": True},
                label="Has a price", type="bool", formula="price > 0", if_unknown="fail",
                reason="free or no price")
    if "custom_filters" in changes:
        out = [m for m in out if not re.fullmatch(r"filter_\d+", m["name"])]
        out = [normalize({"name": f"filter_{i}", "type": "bool", "ask": q, "pass": {"is": True},
                          "sources": ["text"] + (["photos"] if photos else [])})
               for i, q in enumerate(changes["custom_filters"] or [], 1) if str(q).strip()] + out
    return out


def replace_asked(metrics: list[dict], markers) -> list[dict]:
    """v3 markers given whole: the asked metrics become them, gates on a
    listing fact (rooms) kept; formulas and scores stay."""
    new = from_markers(markers)
    old = {m["name"]: m for m in metrics if m["ask"] and m["type"] != "score"}
    for m in new:
        if m["pass"] is None and old.get(m["name"], {}).get("pass") and "listing" in m["sources"]:
            m["pass"], m["if_unknown"] = old[m["name"]]["pass"], old[m["name"]]["if_unknown"]
    names = {m["name"] for m in new}
    return new + [m for m in metrics if not (m["ask"] and m["type"] != "score") and m["name"] not in names]


def replace_scores(metrics: list[dict], ratings) -> list[dict]:
    """v3 ratings given whole: the scores become them."""
    return [m for m in metrics if m["type"] != "score"] + from_ratings(ratings)


def legacy_view(metrics: list[dict]) -> dict:
    """The v3 threshold fields as the metrics now say them, for the API's
    readers that still ask (the MCP tools)."""
    by = {m["name"]: m for m in metrics}
    bound = lambda name, key: ((by.get(name) or {}).get("pass") or {}).get(key)
    gated = lambda name: bool((by.get(name) or {}).get("pass"))
    as_int = lambda v: None if v is None else int(v)
    return {"min_price": as_int(bound("price", "min")), "max_price": as_int(bound("price", "max")),
            "min_profit": as_int(bound("profit", "min")), "min_value_factor": bound("value_factor", "min"),
            "max_distance_km": bound("distance_km", "max"), "include_auctions": not gated("buyable"),
            "include_free": not gated("priced"),
            "custom_filters": [m["ask"] for m in metrics if re.fullmatch(r"filter_\d+", m["name"])] or None}


def criteria_view(metrics: list[dict]) -> dict:
    """The place criteria's v3 bounds as the metrics now say them: what the
    editor sends back unchanged must not read as a change."""
    by = {m["name"]: m for m in metrics}
    bound = lambda name, key: ((by.get(name) or {}).get("pass") or {}).get(key)
    transit = ((by.get("transit") or {}).get("pass") or {}).get("in") or []
    return {"price_min": bound("price", "min"), "price_max": bound("price", "max"),
            "rooms_min": bound("rooms", "min"), "rooms_max": bound("rooms", "max"),
            "area_min": bound("living_area_m2", "min"), "area_max": bound("living_area_m2", "max"),
            "max_road_noise_db": bound("road_noise", "max"),
            "min_oev_class": max((c for c in transit if c in OEV), key=OEV.index, default=None),
            "exclude_temporary": bool((by.get("permanent") or {}).get("pass")),
            "exclude_furnished": bool((by.get("is_furnished") or {}).get("pass"))}


def migrate(session) -> int:
    """Every hunt still on v3 markers, ratings and threshold fields gets the
    metrics they amount to. What they were stays in `pre_metrics`, and the
    place criteria lose the bounds that are gates now."""
    from sqlalchemy import select

    from dealcourier.db.models import SearchItem

    moved = []
    for hunt in session.scalars(select(SearchItem)):
        config = dict(hunt.config or {})
        if "metrics" in config:
            continue
        found = validate(from_legacy(hunt), strict=False)
        criteria = dict(hunt.property_criteria) if hunt.property_criteria is not None else None
        config["pre_metrics"] = {
            "markers": config.pop("markers", None), "ratings": config.pop("ratings", None),
            "criteria": {k: criteria[k] for k in CRITERIA if k in criteria} if criteria else None,
            "fields": {k: getattr(hunt, k) for k in FIELDS}}
        config["metrics"] = found
        hunt.config = config
        if criteria is not None:
            hunt.property_criteria = {k: v for k, v in criteria.items() if k not in CRITERIA}
        moved.append(hunt)
    session.commit()
    for hunt in moved:   # price per m² for everything already matched
        recompute(session, hunt)
    return len(moved)
