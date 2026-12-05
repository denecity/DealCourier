# Metrics

A hunt's metrics are everything it knows, asks or requires about a listing,
in one list: `SearchItem.config["metrics"]`. They replace the v3 markers,
ratings and the threshold fields (price bounds, rooms, area, noise, transit
class, distance, value factor, profit, auctions, free listings).

## A metric

```json
{
  "name": "price_per_m2",              // identifier; the hunt column it is stored in
  "label": "Price per m²",
  "type": "number",                    // number | bool | choice | text | score
  "formula": "price / living_area_m2", // either a formula ...
  "ask": null,                         // ... or a question / rubric the AI answers
  "sources": ["text"],                 // ask only: listing | alert | text | photos
  "choices": [],                       // choice only
  "pass": {"max": 35},                 // optional gate, see below
  "if_unknown": "pass",                // pass | fail, when the value is missing
  "weight": 1.0,                       // score only: its weight in the rank
  "pin": true,                         // shown as a bullet under the price
  "unit": "per m²",                    // "money" formats in the listing's currency
  "decimals": 1,
  "better": "lower",                   // lower | higher: colours the value
  "good": 25, "bad": 35                // optional bands for the colour
}
```

* **Formula metrics** are computed from the listing: its fields, attributes,
  the hunt's columns (judgement, location, travel) and a few functions. A
  formula whose input is missing gives no value, shown as `—`.
* **AI metrics** (`ask`) are what markers were: the model answers them from
  the listing data, the alert, the text or the photos.
* **Score metrics** are what ratings were: the judge rates them 0–100
  (`rating_<name>`), and the rank is their weighted mean. `overall` is one.

## Gates

`pass` is `{"min": x, "max": y}` for numbers and scores, `{"is": true|false}`
for bools, `{"in": [...]}` for choices. A listing that fails a gate is
rejected (before the AI) or failed (after it) with the reason, e.g.
`Price per m² 38 above 35`.

Each gate runs as early as its inputs allow, never where the user has to
say: a formula over listing fields runs in `rules`, before anything costs;
one over the location report in `location_rules`; an AI answer from the text
in `marker_rules`; anything from the photos or the judgement in `decide`. A
value that a later component may still fill (rooms read from the text) is
checked again there, and `if_unknown: fail` only applies once nothing can
fill it any more.

## Formulas

Safe expressions, parsed and checked, never `eval`ed: numbers, strings,
`+ - * / // % **`, comparisons, `and or not`, `x if cond else y`, `in`
against a list, and the functions

| function | value |
|---|---|
| `min(a, b, …)`, `max(…)`, `abs(x)`, `round(x, n)` | as in Python; any missing argument → none |
| `coalesce(a, b, …)` | the first value that is known |
| `known(x)` | whether `x` has a value |
| `report("road_noise_db")` | a key of the location report |
| `transit_class()` | the ÖV class (`A`–`D`, `none`) once checked |
| `in_areas()` | inside one of the hunt's search areas |
| `commutes_ok()` | every place within its minutes limit |
| `commute_ok(anchor)` | one place within its limit |
| `travel_minutes(anchor)` | door-to-door minutes to one place (anchor = place_id or exact label) |
| `travel_transfers(anchor)`, `walk_minutes(anchor)` | changes, and the walking part, of that trip |
| `commute_weighted()` | anchor-weighted mean of the minutes |
| `distance_to(anchor)` | straight-line km to one place |
| `area_label()` | the search area the listing lies in |
| `temporary()` | a sublet or fixed-term let, by flag or text |
| `buyable()` | not a pure auction |

A formula may also name another metric (a score by its name: `overall`).
The full list, with types and the component that fills each, is generated
from `pipeline/registry.py` (`describe_metric_system`); names, report keys,
anchors and circular references are checked when a hunt is saved
(`pipeline/validation.py`, docs/mcp-analytics-spec.md).

Any name a listing does not have is missing, so `price / living_area_m2` is
`—` for a listing without an area.

## Scope checks

Not metrics: the checks that keep a hunt to what it searches, set in its
What and Where cards. Duplicates, offer type and kind of home, rooms in a
shared flat when not hunting one, and Flatfox's premium-only period.

## Display

* Pinned metrics are bullets right under the price, value and distance.
* Gates are listed in the Why, each with its verdict and the AI's reason.
* Score metrics are the Why's bars.
* Every other metric is with the facts.
* Every number, yes/no and choice metric is a list column: shown on rows,
  sorted and filtered by.

## Versions and recomputing

Formula values are stored in the hunt's table when the pipeline runs and
recomputed for every listing when the hunt's metrics change, so editing a
formula shows at once with no AI call. The detail view always computes them
fresh. Only what judges a listing changes the pipeline version: a metric's
label, pin, unit, decimals or colours do not.

## Migration

On start, a hunt without `config["metrics"]` gets them from its markers,
ratings, place criteria and threshold fields; the old ones stay in
`config["pre_metrics"]`. The API and MCP tools still accept the old fields
(`min_price`, `custom_filters`, …) and write them into the metrics.
Search queries read their bounds (price, rooms, area) from the `price`,
`rooms` and `living_area_m2` metrics.
