# MCP metrics and analytics

Spec of 2026-10-13 (Denis Titov), as built. Goal: an agent can discover
every field and function, build any per-hunt metric without guessing, and
tune a hunt against its own past evaluations before changing it.

## Where it lives

| Piece | Code |
|---|---|
| Registry: functions, variables, report keys, metric schema, grammar | `pipeline/registry.py` |
| Save-time validation (`Scope`, `audit`, `check`) | `pipeline/validation.py` |
| `describe_metric_system` output | `pipeline/describe.py` |
| Config versions (`search_item_versions` table) | `db/versions.py` |
| Stats, evaluations, simulation, labels, term stats | `analytics.py` |
| MCP tools | `mcp_server.py` |
| One-tap label in the app | `POST /api/hunts/{id}/items/{listing}/label`, Good / Bad in the detail view |

## Tools

All read-only except `create_hunt`, `update_hunt` and `label_evaluation`.
Every description is under 1500 characters (a test pins it) and points to
`describe_metric_system` for the language.

* `describe_metric_system(hunt_id?, kind?, name?)`
* `create_hunt(..., validate_only)`, `update_hunt(..., add_metrics, remove_metrics, decide, display, views, term_decay, term_min_observations, validate_only, revert_to)`
* `list_hunt_versions(hunt_id)`
* `get_hunt_stats(hunt_id, since?, until?, group_by?)`
* `list_evaluations(hunt_id, where?, failed_gate?, stage_reached?, alerted?, label?, since?, until?, fields?, sort?, order?, limit?, cursor?)`, `get_evaluation(evaluation_id, include?)`
* `simulate_hunt(hunt_id, changes, sample?, limit?, rerun?, confirm_cost?)`
* `label_evaluation(evaluation_id, label, reason?, tags?)`, `list_labels(hunt_id, since?)`
* `get_term_stats(hunt_id, since?, sort?, limit?)`

`get_hunt` also returns `version_id` and `metric_problems`.

## Decisions

* **Errors only for what changed.** A metric the hunt already had, unchanged,
  never blocks a save: what is wrong with it is a warning (and shows in
  `get_hunt.metric_problems`). New or edited metrics are checked strictly.
  Metrics the preset generates are not the caller's to fix either.
* **Open-ended attributes.** Sources set attributes the registry cannot list
  one by one. A name is accepted if it is registered, a hunt column, a metric
  of the hunt, or an attribute seen on the latest 500 stored listings of the
  hunt's sources. Anything else is an error with the closest names.
* **Stage check.** Gate stages are inferred from inputs (docs/metrics-spec.md),
  so a gate cannot run before its inputs exist. What the save checks instead:
  a function or variable whose producing component the hunt does not run
  (`commutes_ok()` without `travel`, `value_factor` without `ai_judge`).
* **Formulas name metrics.** A formula and a `where` filter can read any
  metric of the hunt by name (`overall`, `price_per_m2`); the gate stage
  follows through the referenced metric's inputs; circles are rejected.
* **`add_metrics` / `remove_metrics`** on `update_hunt` and in
  `simulate_hunt.changes`, so the agent never has to send back 30 metrics
  to add three. `metrics` still replaces the whole list.
* **Labels**: good | bad | maybe. "Alerted" means the model passed it (an
  unpass by the user does not undo that). Precision = good / (good + bad)
  among alerted; missed = good labels on listings that did not alert.
* **Calibration suggestion** uses `rank` (what the threshold is compared
  with), stored in `config.calibration.suggested` with ≥ 30 good/bad labels,
  never applied by itself. The daily target calibration keeps it.
* **Cheap simulation** recomputes scope checks, every gate, the rank and the
  threshold from the stored row; a listing stopped before a stage the new
  configuration needs is `undecided` (with the stage), not guessed. Full
  mode reruns the stale stages (and the ones never reached) on an in-memory
  copy in a session that is rolled back: nothing is written. Above
  `simulate_model_budget` model calls (config, default 50) it asks for
  `confirm_cost=true` first.
* **Versions** snapshot every configuration field except the term pool, the
  webhook, and derived config (calibration, hidden columns, term kinds). A
  save that changes nothing makes no version. Existing hunts get a
  `baseline` version on first start. Evaluations made before versions are
  mapped to a version by their pipeline version where one matches.

## Open questions, answered from the code

* **Does travel store minutes per anchor?** Yes: a `<label>_min` hunt column
  per anchor and every trip in `geo_report.commutes` (minutes, transfers,
  walk_minutes, stops, mode, estimated). Trips now also carry the anchor's
  `place_id`; older ones are matched by coordinates, then label.
* **Router and departure.** transport.opendata.ch, the fastest of the first
  four connections leaving 07:45 on the next Tuesday–Thursday, plus walking to
  and from the nearest stops at 80 m/min; under 0.9 km the walking time;
  outside Switzerland or without a timetable answer, a labelled estimate.
  Only transit is computed; per-anchor modes are not configurable (the
  `mode` argument accepts `"transit"` only and says so).
* **Are stage outputs stored for every evaluated listing?** Yes. The hunt's
  table holds every component's output for every listing, and each decision
  adds a `judgements` row with all outputs. A listing rejected early has no
  outputs for the stages it never reached, which is what `undecided` means.
* **Retention.** Hunt rows and judgements are kept for the hunt's life.
  Photos are not stored (URLs only); reasoning is a text column.
* **Model cost.** `judgements.cost_usd` exists but nothing fills it, and
  tokens are not recorded: `get_hunt_stats.cost` reports listings judged per
  model and average duration, and says cost is not tracked.
* **Where is the one-tap label?** In the listing detail's action bar (Good /
  Bad, highlighted when set), which is where an alert opens. An alert's own
  buttons exist on Android only, so the label stays in the app.

## Not done

* Token and cost tracking per model call (needs the provider clients to
  return usage).
* A label control on inbox rows (only the detail view has one).
* Full-mode simulation of changed anchors creates no places; a simulated
  anchor edit therefore leaves the new anchor's minutes null.
