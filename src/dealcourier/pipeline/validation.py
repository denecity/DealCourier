"""Save-time checks of a hunt's metrics against the registry (docs/mcp-analytics-spec.md §1.4).

`metrics.validate` makes each metric well-formed on its own; `audit` checks
what it refers to, for the hunt it belongs to: every function, variable,
report key, anchor and metric a formula names exists for this hunt, the
component that produces it runs in this hunt, and formula metrics do not
refer to each other in a circle. Every error names the metric, the token,
the alternatives and one corrected example.

A metric the hunt already had, unchanged, is never an error: a hunt saved
before these checks keeps working, and what is wrong with it comes back as a
warning (an anchor deleted since, a report key renamed).
"""

import ast
import difflib
import json
from dataclasses import dataclass, field

from dealcourier.pipeline import metrics, registry


@dataclass
class Scope:
    """What the names in a hunt's formulas can resolve to."""

    preset: str = "item"
    components: list[str] = field(default_factory=lambda: list(metrics.DEFAULT_STEPS))
    anchors: list = field(default_factory=list)
    areas: list = field(default_factory=list)
    # Attribute names seen on stored listings from the hunt's sources: a
    # source may set ones the registry does not document.
    attributes: set = field(default_factory=set)

    @classmethod
    def of(cls, hunt, session=None) -> "Scope":
        """`session`: the one the hunt is being saved in, so anchors whose
        places it just made are found (default: the hunt's own)."""
        from sqlalchemy.orm import object_session

        from dealcourier.pipeline.config import Criteria, components

        criteria = Criteria.from_item(hunt) if getattr(hunt, "property_criteria", None) is not None else None
        anchors = _anchors(hunt, session or object_session(hunt)) if criteria else []
        return cls(preset=(getattr(hunt, "config", None) or {}).get("preset") or "item",
                   components=components(hunt) or list(metrics.DEFAULT_STEPS),
                   anchors=anchors,
                   areas=list(criteria.areas) if criteria else [],
                   attributes=seen_attributes(getattr(hunt, "platforms", None) or []))

    def columns(self) -> set[str]:
        """Hunt columns and listing fields a formula may read by name."""
        from dealcourier import pipeline
        from dealcourier.db import hunts
        from dealcourier.db.models import Listing
        from dealcourier.pipeline.components import minutes_column

        out = (set(hunts.COLUMNS) | {c.name for c in Listing.__table__.c} | set(registry.ATTRIBUTES)
               | self.attributes)
        for name in self.components:
            step = pipeline.REGISTRY.get(name)
            if step is not None:
                out |= set(step.produces)
        if "travel" in self.components:
            out |= {minutes_column(a.label) for a in self.anchors}
        return out - {"attributes", "images"}

    def anchor_list(self) -> str:
        if not self.anchors:
            return "this hunt has no anchors (property_criteria.anchors)"
        return ", ".join(f"{a.place_id} = \"{a.label}\"" if a.place_id is not None else f"\"{a.label}\""
                         for a in self.anchors)


def _anchors(hunt, session) -> list:
    """The hunt's anchors with their places' labels and coordinates, read in
    `session` (pipeline/config reads them in a session of its own)."""
    from sqlalchemy import select

    from dealcourier.db.models import Place
    from dealcourier.pipeline.config import Criteria

    raw = [a for a in (hunt.property_criteria or {}).get("anchors") or [] if isinstance(a, dict)]
    ids = [a["place_id"] for a in raw if a.get("place_id") is not None]
    if ids and session is not None:
        places = {p.id: p for p in session.scalars(select(Place).where(Place.id.in_(ids)))}
        raw = [{**a, "label": places[a["place_id"]].label, "lat": places[a["place_id"]].lat,
                "lon": places[a["place_id"]].lon} if a.get("place_id") in places else a for a in raw]
    return list(Criteria.from_dict({"anchors": raw}).anchors)


def seen_attributes(sources: list[str], sample: int = 500) -> set[str]:
    """Attribute keys on the latest stored listings of these sources."""
    from sqlalchemy import select

    from dealcourier.db.engine import get_session
    from dealcourier.db.models import Listing

    if not sources:
        return set()
    try:
        session = get_session()
    except Exception:   # no database (a unit test of the checks alone)
        return set()
    try:
        rows = session.scalars(select(Listing.attributes).where(Listing.source.in_(sources))
                               .order_by(Listing.id.desc()).limit(sample))
        return {k for found in rows for k in (found or {}) if str(k).isidentifier()}
    finally:
        session.close()


def _close(word: str, options, n: int = 3) -> list[str]:
    return difflib.get_close_matches(word, sorted(options), n=n, cutoff=0.6)


def _example(m: dict, formula: str) -> str:
    return json.dumps({"name": m["name"], "type": m["type"], "formula": formula}, ensure_ascii=False)


def _fix(m: dict, bad: str, good: str) -> str:
    return _example(m, m["formula"].replace(bad, good, 1))


def check_formula(m: dict, scope: Scope, by: dict, extra=frozenset()) -> tuple[list[str], set[str]]:
    """(errors, the hunt's metrics it names) for one formula metric; `extra`
    are names the caller adds (a where-filter's platform, label, ...)."""
    errors, refs = [], set()
    formula = m["formula"]
    try:
        tree = metrics.parse(formula)
    except metrics.MetricError as e:
        return [f"{m['name']}: {e}"], refs
    called = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    known = scope.columns() | set(extra)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            entry = registry.FUNCTION_BY_NAME[node.func.id]
            if entry.requires and entry.requires not in scope.components:
                errors.append(f"{m['name']}: {entry.name}() needs the {entry.requires} component, which this "
                              f"hunt does not run (it runs {', '.join(scope.components)}); its value would "
                              "always be null")
            for i, arg in enumerate(node.args):
                kind = entry.args[min(i, len(entry.args) - 1)] if entry.args else "any"
                errors += _check_arg(m, entry, kind, arg, scope)
        elif isinstance(node, ast.Name) and id(node) not in called and node.id.lower() not in metrics.LITERALS:
            name = node.id
            if name in by and not (name == m["name"] and metrics.is_alias(m)):
                refs.add(name)
            elif name == m["name"] and metrics.is_alias(m):
                if name not in known and name not in registry.BY_NAME:
                    errors.append(_unknown(m, name, scope, by, known))
            elif name in registry.BY_NAME:
                entry = registry.BY_NAME[name]
                if entry.requires and entry.requires not in scope.components:
                    errors.append(f"{m['name']}: {name} is produced by the {entry.requires} component, which "
                                  f"this hunt does not run (it runs {', '.join(scope.components)}); it would "
                                  "always be null")
            elif name not in known:
                errors.append(_unknown(m, name, scope, by, known))
    return errors, refs


def _unknown(m, name, scope, by, known) -> str:
    options = set(by) | set(registry.BY_NAME) | known
    near = _close(name, options)
    hint = (f" Did you mean {', '.join(near)}? Example: {_fix(m, name, near[0])}" if near else
            " Names a formula can read: the hunt's metrics, the built-in variables and listing attributes; "
            "describe_metric_system(hunt_id=...) lists them.")
    return f"{m['name']}: unknown name '{name}' in formula {m['formula']!r}.{hint}"


def _check_arg(m, entry, kind, arg, scope) -> list[str]:
    literal = arg.value if isinstance(arg, ast.Constant) else None
    if kind == "report_key":
        if not isinstance(literal, str):
            return [f"{m['name']}: report() takes a quoted key, e.g. report(\"road_noise_db\")"]
        if literal not in registry.REPORT_BY_NAME:
            keys = [e.name for e in registry.REPORT_KEYS]
            near = _close(literal, keys, 1) or ["road_noise_db"]
            return [f"{m['name']}: unknown report key '{literal}' in report(\"{literal}\"). Valid keys: "
                    f"{', '.join(keys)}. Example: {_fix(m, literal, near[0])}"]
        writer = registry.REPORT_BY_NAME[literal].requires
        if writer not in scope.components:
            return [f"{m['name']}: report key '{literal}' is written by the {writer} component, which this "
                    "hunt does not run; it would always be null"]
        return []
    if kind == "anchor":
        if isinstance(literal, bool) or not isinstance(literal, (int, str)):
            return [f"{m['name']}: {entry.name}() takes an anchor's place_id or its exact label as a "
                    f"literal; this hunt's anchors: {scope.anchor_list()}. Example: "
                    + _example(m, f"{entry.name}({scope.anchors[0].place_id})" if scope.anchors
                               and scope.anchors[0].place_id is not None else f"{entry.name}(2)")]
        if registry.find_anchor(scope.anchors, literal) is None:
            shown = f'"{literal}"' if isinstance(literal, str) else str(literal)
            near = (_close(literal, [a.label for a in scope.anchors], 1) if isinstance(literal, str) else [])
            good = next((a for a in scope.anchors if a.label in near), scope.anchors[0] if scope.anchors else None)
            fix = (" Example: " + _fix(m, shown, str(good.place_id) if good.place_id is not None
                                       else f'"{good.label}"')) if good else ""
            return [f"{m['name']}: no anchor {shown} in {entry.name}({shown}). This hunt's anchors "
                    f"(place_id = label): {scope.anchor_list()}.{fix}"]
        return []
    if kind == "mode" and literal not in registry.MODES:
        return [f"{m['name']}: {entry.name}() mode must be one of {', '.join(registry.MODES)} (the mode the "
                f"travel component computes; walk_minutes(anchor) gives the walking part). Example: "
                + _fix(m, ast.unparse(arg), '"transit"')]
    return []


def _cycles(refs: dict[str, set[str]]) -> list[list[str]]:
    out, done = [], set()

    def visit(name, path):
        if name in path:
            cycle = path[path.index(name):] + [name]
            if set(cycle) not in [set(c) for c in out]:
                out.append(cycle)
            return
        if name in done:
            return
        for nxt in refs.get(name, ()):
            visit(nxt, path + [name])
        done.add(name)

    for name in refs:
        visit(name, [])
    return out


def audit(found: list[dict], scope: Scope, previous: list[dict] | None = None) -> tuple[list[str], list[str]]:
    """(errors, warnings) for a hunt's whole metric list. Errors only for
    metrics that are new or changed against `previous`."""
    by = {m["name"]: m for m in found}
    old = {m["name"]: metrics.judged([m])[0] for m in previous or []}
    errors, warnings, refs = [], [], {}
    for m in found:
        problems = []
        if m["formula"]:
            problems, refs[m["name"]] = check_formula(m, scope, by)
        if m["unit"] is not None and m["type"] in ("bool", "choice") and not problems:
            warnings.append(f"{m['name']}: unit is shown only for number and score metrics")
        changed = old.get(m["name"]) != metrics.judged([m])[0]
        (errors if changed else warnings).extend(problems)
    for cycle in _cycles(refs):
        message = (f"{cycle[0]}: formulas refer to each other in a circle ({' -> '.join(cycle)}); "
                   "compute one of them from listing fields instead")
        changed = any(old.get(n) != metrics.judged([by[n]])[0] for n in cycle[:-1])
        (errors if changed else warnings).append(message)
    return errors, warnings


def check(found: list[dict], scope: Scope, previous: list[dict] | None = None) -> list[str]:
    """Raise MetricError with every error; return the warnings."""
    errors, warnings = audit(found, scope, previous)
    if errors:
        raise metrics.MetricError("; ".join(errors))
    return warnings
