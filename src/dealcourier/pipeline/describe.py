"""The metric system, described from the registry (describe_metric_system).

Generated, never written by hand: what the registry declares is what
formulas accept and what validation checks, so this cannot fall behind.
"""

from dealcourier.pipeline import metrics, registry, validation

KINDS = ("function", "variable", "report_key", "metric", "marker")
WORKFLOW = ("describe_metric_system(hunt_id) -> write metrics -> simulate_hunt(hunt_id, changes) to see "
            "values and flips on stored listings -> update_hunt (add_metrics to keep the rest) -> "
            "get_hunt_stats / list_evaluations to watch it. create_hunt and update_hunt take "
            "validate_only=true to check without saving.")


class DescribeError(ValueError):
    pass


def _hunt_section(hunt, scope: validation.Scope) -> dict:
    from dealcourier.pipeline.components import minutes_column

    found = metrics.of(hunt)
    _, problems = validation.audit(found, scope, found)
    return {
        "hunt_id": hunt.id, "name": hunt.name, "preset": scope.preset, "components": scope.components,
        "anchors": [{"place_id": a.place_id, "label": a.label, "max_minutes": a.max_minutes,
                     "weight": a.weight, "column": minutes_column(a.label) if "travel" in scope.components else None,
                     "use": f"travel_minutes({a.place_id if a.place_id is not None else repr(a.label)})"}
                    for a in scope.anchors],
        "areas": [{"label": a.label, "radius_km": a.radius_km} for a in scope.areas],
        "metrics": [{"name": m["name"], "kind": "metric", "type": m["type"],
                     "source": "score" if m["type"] == "score" else "formula" if m["formula"] else "ask",
                     "definition": m["formula"] or m["ask"], "pass": m["pass"], "pin": m["pin"]}
                    for m in found],
        "markers": [m["name"] for m in found if m["ask"] and m["type"] != "score"],
        "attributes_seen": sorted(scope.attributes - set(registry.BY_NAME)),
        "problems": problems,
    }


def _available(entry, scope) -> bool:
    return scope.preset in entry.presets and (not entry.requires or entry.requires in scope.components)


def describe(hunt=None, kind: str | None = None, name: str | None = None) -> dict:
    if kind is not None and kind not in KINDS:
        raise DescribeError(f"kind must be one of {', '.join(KINDS)}")
    scope = validation.Scope.of(hunt) if hunt is not None else None
    if name is not None:
        entry = registry.BY_NAME.get(name) or registry.REPORT_BY_NAME.get(name)
        if entry is not None:
            out = entry.full()
            if scope is not None:
                out["available_in_this_hunt"] = _available(entry, scope)
            return out
        if hunt is not None:
            m = next((m for m in metrics.of(hunt) if m["name"] == name), None)
            if m is not None:
                return {"kind": "metric", **m}
        if name in registry.METRIC_SCHEMA:
            return {"name": name, "kind": "metric_field", "doc": registry.METRIC_SCHEMA[name]}
        names = list(registry.BY_NAME) + list(registry.REPORT_BY_NAME)
        raise DescribeError(f"nothing named {name!r}; try one of "
                            f"{', '.join(validation._close(name, names, 5)) or ', '.join(names[:10])}")
    if kind in ("metric", "marker"):
        if scope is None:
            raise DescribeError(f"kind={kind} needs a hunt_id: metrics and markers are the hunt's own")
        section = _hunt_section(hunt, scope)
        listed = section["metrics"] if kind == "metric" else [
            m for m in section["metrics"] if m["name"] in section["markers"]]
        return {"hunt_id": hunt.id, kind + "s": listed, "problems": section["problems"]}
    out = {"workflow": WORKFLOW}
    hidden = 0
    for k, plural in (("function", "functions"), ("variable", "variables"), ("report_key", "report_keys")):
        if kind not in (None, k):
            continue
        shown = []
        for e in registry.entries(k):
            if scope is not None and not _available(e, scope):
                hidden += 1
                continue
            shown.append(e.line() | ({"example": e.example} if k == "function" else {}))
        out[plural] = shown
    if scope is not None:
        out["hunt"] = _hunt_section(hunt, scope)
        out["not_available_in_this_hunt"] = hidden
    if kind is None:
        out["metric_schema"] = registry.METRIC_SCHEMA
        out["hunt_fields"] = registry.HUNT_FIELDS
        out["grammar"] = registry.GRAMMAR
        out["examples"] = registry.EXAMPLES
        out["other_attributes"] = list(registry.ATTRIBUTES)
    return out
