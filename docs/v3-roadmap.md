# DealCourier v3: unified core, staged roadmap

Agreed design, written 2026-10-10. **Each stage below is one session.**
A session starts by reading §0 (directives), §1 (project map), the stage's own
section, and only the §2-§8 parts that stage names.

## Status

| Stage | | Status |
|---|---|---|
| 0 | Baseline | ☑ |
| 1 | Users and ownership | ☐ |
| 2 | Connector base | ☐ |
| 3 | Shared listings, intake, hunt tables | ☐ |
| 4 | Scheduler and action log | ☐ |
| 5 | Geo layer (country-agnostic) | ☐ |
| 6 | Pipeline framework, deterministic components | ☐ |
| 7 | AI components and markers | ☐ |
| 8 | Decide, calibration, statistics | ☐ |
| 9 | Hunt workspace UI and map | ☐ |
| 10 | Presets and hunt drafting | ☐ |
| 11 | Cleanup | ☐ |

A session ticks its stage here and adds a 3-5 line hand-off note under its
stage section (what changed, anything the next stage must know).

---

## 0. Directives

1. **Change, don't add.** v3 must end *smaller* than v1 (baseline 15,200
   non-blank lines in `src`, target ≈ 9,500, see §9). Prefer modifying and
   deleting existing code over writing new code next to it. Code a stage
   replaces is deleted in the same stage. A stage that grows `src` must say
   why in its hand-off note. The owner reviews diffs in the IDE.
2. **Never delete data** except by deleting a whole hunt (its own table and
   judgements; shared listings stay). Listings are unpassed, dismissed,
   shortlisted, marked gone, never removed.
3. **One stage per session.** Don't start the next stage; don't refactor
   outside the stage's scope.
4. **Keep the app running.** At the end of every stage the app starts,
   scrapes, judges and alerts, and `uv run pytest` is green.
5. **Test what you replace before you replace it.** Capture current behaviour
   (fixtures, verdicts on a sample), then change it.
6. **Migrations run on a copy first.** Any schema change ships with a
   migration, run against a copy of `data/dealcourier.db` before touching the
   real one.
7. **No bot-protection evasion.** Sites behind DataDome, Cloudflare challenges
   or captchas are unavailable (see `docs/real-estate-spec.md`). Alternatives
   are official APIs, feeds and alert emails.
8. **No country is special in the core.** Country-specific knowledge lives in
   connectors and geo providers (§5), never in models, pipeline, scheduler
   or UI code.

---

## 1. Project map (as of v1.2)

Python 3.11+, managed with `uv`. Developed on Windows (PowerShell and Git
Bash). FastAPI serves an API and a vanilla-JS dashboard (no build step).
SQLite via SQLAlchemy ORM, WAL mode. Run: `uv run python -m dealcourier.main`
(or `start.bat`); tests: `uv run pytest`. Config: `config.yaml` (gitignored;
template `config_init.yaml`), written comment-preserving by
`config.set_config_value`; secrets are write-only in the UI.

```
src/dealcourier/
  main.py                 startup: config → db → logging → prompts → eval workers → scheduler → web
  config.py               Config dataclass, YAML/env loading, set_config_value, SECRET_KEYS
  settings.py             runtime settings in the DB `settings` table (shop toggles, interval,
                          pause, saved filters, mailbox watermark); platform lists
  distance.py             Swiss postcode CSV (data/swiss_postcodes.csv), haversine, home origin
  timeutil.py             naive-UTC now
  db/models.py            Listing (goods + property columns), SearchItem (= hunt; kind, criteria),
                          SearchTermStat, Product, ScrapeRun(+Platform), Prompt, Setting, GeoCache
  db/engine.py            init_db, WAL pragmas, ad-hoc column migrations list
  scrapers/               goods keyword scrapers: base (RawListing, search_multiple), tutti, ricardo, anibis
  realestate/
    criteria.py           property hunt criteria + prefilter + location limits
    sources/              flatfox (API), realadvisor (RSC pages), tutti (real-estate search)
    mailalerts.py         Homegate / ImmoScout24 / Comparis alert emails over IMAP
    scrape.py             store(), locate(), Flatfox premium release
    dedupe.py             cross-source duplicates (SMG id, location, photo hash)
    geo.py                Swiss geo services (geo.admin, WMS noise, transport.opendata, Overpass) + cache
    location.py           location report;  market.py comparables;  images.py photos + vision
    evaluator.py          property evaluation pipeline
  scheduler/
    runner.py             30-min scrape cycle, per-platform workers, mail poll job
    eval_queue.py         evaluation worker threads
    term_scoring.py       search-term yield scoring and sampling;  progress.py live progress
  ai/
    client.py, providers/ OpenAI-compatible chat + vision
    prompts.py            DEFAULT_PROMPTS, seeded into the DB, editable in the UI
    evaluator.py          goods evaluation (prefilter, one AI call, thresholds); dispatches homes
    generation.py         term pools, AI hunt drafting
  knowledge/products.py   product value knowledge from goods evaluations
  notifications/discord.py
  mcp_server.py, web/mcp_mount.py   hunt-management tools for Claude (MCP)
  web/app.py              FastAPI app, auth middleware, routers, static
  web/auth.py             Google sign-in, allowed_emails, localhost bypass
  web/routers/            dashboard (listings), hunts (list, triage), search_items (CRUD), properties
                          (homes list/map/heat/geo search), settings (config, shops, mail, notifications),
                          scheduler, prompts, analytics, logs
  web/frontend/templates/index.html
  web/frontend/static/js/ core (globals), utils (esc, safeUrl, triage helpers), rail (go(), huntsCache),
                          deals, homes, homemap (Leaflet), hunts, homehunt, engine, settings, charts, main
  web/frontend/static/css/ themes.css (colour tokens, dark + light; components use tokens only), app.css
tests/                    pytest; conftest.py isolates config + DB per test (`db` fixture);
                          fixtures/mail/*.eml (redacted real alerts)
docs/                     real-estate-spec.md (source research, v1 homes design), this file
scripts/                  one-off backfills, postcode refresh, tunnel
```

**Conventions to keep:** comments explain *why*; JS is plain globals loaded
in order by `index.html` (watch for name clashes across files); every colour
is a token in `themes.css`; prompts are seeded defaults the user can override;
external calls never raise into the pipeline (log, return nothing).

---

## 2. Decisions

| # | Decision |
|---|---|
| D1 | Users: family and close friends, ≤ 10, Google sign-in, emails added by hand. One shared AI key paid by the owner. |
| D2 | Hunts belong to one user (`owner_id`); no sharing yet, but don't assume single-viewer forever. |
| D3 | One SQLite file for everyone, local, single process. Cloudflare D1 kept as an option: no SQLite tricks beyond JSON functions and `ALTER TABLE ADD COLUMN`. |
| D4 | No "kinds" in code. Behaviour comes from hunt configuration; presets ("flat", "second-hand item", "job") only pre-fill it. |
| D5 | Never delete listings or judgements (directive 2). |
| D6 | History = normalised results, not source payloads: listing field versions, derived events, every judgement, the triage log. No raw HTML/JSON/email bodies. |
| D7 | Every pipeline output and custom field is a real column in the hunt's own table. |
| D8 | AI judges each of the hunt's criteria plus an overall rating; the user weights them (overall is one criterion); the pass threshold is calibrated to a target number of passes per day. |
| D9 | Model per hunt (text model; separate vision model if photo markers are used). |
| D10 | Never re-judge automatically; settings changes apply to new listings; a Re-judge all button per hunt. |
| D11 | Per-listing percentile and rarity ("one this good every N days") over a rolling 90-day window. |
| D12 | All connectors extend one base class with one contract (smallest common denominator). |
| D13 | One thread per connector, continuous, adaptive pacing; one DB writer thread; AI evaluation in its own workers. |
| D14 | Fair share per hunt within each connector's budget. |
| D15 | Action log: 30 days in full, then daily per-hunt/per-connector summaries kept forever. |
| D16 | Mobile: responsive, installable web app (PWA). Alerts stay on Discord for now. |
| D17 | Small incremental stages, one session each (directive 3). |
| D18 | Not Switzerland-specific. Countries are a property of connectors and geo providers. Today's Swiss services become the CH provider; other countries (e.g. Kleinanzeigen in DE) plug in later. |

---

## 3. Core model

```
users            id, email, name, is_admin, created_at
hunts            id, owner_id, name, enabled, preset, config JSON, model, vision_model,
                 currency, pipeline_version, created_at, updated_at
places           id, user_id, label, lat, lon, country          -- home, work, … (per user)
listings         id, source, source_id, url, first_seen, last_seen, status (active|gone),
                 title, text, price, currency, price_period (once|month|year|hour),
                 country, lat, lon, geo_precision (exact|address|postcode|place),
                 postcode, place, address, images JSON, attributes JSON, entity_id
listing_versions id, listing_id, seen_at, changed JSON          -- only fields that changed
events           id, listing_id, at, type (new|price|text|gone|back), detail JSON
hunt_<id>        listing_id PK, matched_at, state, seen_at, shortlisted_at, unpassed_at,
                 dismissed_at, notified_at, pipeline_version, rank, percentile,
                 <a column per component output>, <a column per custom field>
judgements       id, hunt_id, listing_id, pipeline_version, model, at,
                 outputs JSON, cost_usd, duration_ms
triage_log       id, hunt_id, listing_id, user_id, at, action, note
action_log       id, at, connector, hunt_id, action, query, duration_ms, result,
                 error_class, found, new
```

- **`listings` is shared**: fetched, stored and deduplicated once, whichever
  hunts want it (fixes v1's "first hunt to find it owns it").
- **`attributes`** holds what a source knows beyond the core (rooms, m², floor,
  condition, auction end, employer). Free-form; components copy what they
  need into hunt columns.
- **`entity_id`** groups listings that are the same thing across sources; the
  richest member is displayed.
- **`hunt_<id>`** is created with the hunt and gains columns as components and
  custom fields are enabled. Columns are hidden, never dropped, while the hunt
  lives.

---

## 4. Connectors and intake

```python
class Connector:
    name: str; country: str | None        # None = not tied to one country (e.g. mailbox)
    min_gap: float                         # politeness floor between interactions, seconds
    query_types: set[str]                  # "text" | "area" | "feed" | "inbox" | "ids"
    def fetch(self, query: Query) -> Result: ...

@dataclass
class Query:  type: str; value: dict; filters: dict            # filters = optional pushdown
@dataclass
class Result: sightings: list[Sighting]; error: str | None; retry_after: float | None
              # error ∈ None | "blocked" | "format" | "transient" | "auth"
@dataclass
class Sighting:                                                 # core listing fields only
    source: str; source_id: str; url: str; title: str; text: str
    price: int | None; currency: str; price_period: str; country: str | None
    lat: float | None; lon: float | None; geo_precision: str | None
    postcode: str | None; place: str | None; address: str | None
    images: list[str]; attributes: dict; seen_at: datetime
```

- Connectors never touch the database; they return sightings.
- **Drift check:** per connector, the share of sightings with title, price and
  location filled is tracked; a sharp drop is reported as a `format` error.
- **Query generators belong to hunts:** term pool (AI-generated, yield-scored),
  areas, mailbox, re-checks (shortlisted listings, Flatfox premium ends).

**Intake** (single writer thread):
1. Upsert by `(source, source_id)`; write a `listing_versions` row with only
   changed fields; derive `events`.
2. Gone detection only for query types that return everything in scope
   (area, feed); text queries never imply absence.
3. Entity matching: shared ids (e.g. SMG id), then location + price + rooms,
   then photo fingerprint. The richer listing becomes the display member.
4. Match to hunts (the hunt whose generator produced the query, plus every
   hunt whose areas contain the listing): `hunt_<id>` row in state `new`,
   queued for that hunt's pipeline.

---

## 5. Geo layer (country-agnostic)

```python
class GeoProvider:                         # one per country, plus a global fallback
    countries: set[str]                    # {"CH"}; {"*"} for the global one
    def geocode(self, text, country) -> Point | None
    def postcode(self, code, country) -> Point | None
    def travel(self, a, b, mode) -> Minutes | None           # transit | car | bike | walk
    def context(self, point) -> dict                          # noise, transit class, building…
    def map_layers(self) -> list[LayerSpec]                   # base maps and overlays for the UI
```

- **Global provider** (always available): OpenStreetMap geocoding (Nominatim
  or Photon, rate-limited and cached), GeoNames postal codes for any country,
  car/bike/walk times from a public OSM router where available, otherwise a
  labelled distance-based estimate. Base map: OSM/CARTO tiles.
- **CH provider:** today's `realestate/geo.py` and `distance.py`: geo.admin
  geocoding, transport.opendata.ch transit, BAFU noise, ARE transit class,
  building register, swisstopo base maps and overlays.
- A listing's or place's country picks the provider; the global one fills
  whatever the country provider cannot answer. Components (`travel`,
  `location_report`) only call the interface, and their columns exist only if
  some provider can fill them.
- Prices carry their own currency; hunts have a display currency; formatting
  follows the user's locale, not a hard-coded CHF / Swiss apostrophe.

---

## 6. Scheduler

One thread per connector:

```
while running:
    wait until now >= next_at
    hunt  = hunt with the smallest recent share of this connector        (D14)
    query = sample from that hunt's generator for this connector        (Thompson sampling on yield)
    result = connector.fetch(query); log action; push sightings to intake
    next_at = now + gap × jitter(0.8–1.2)
```

The gap adapts:
- **Floor:** `max(min_gap, 2 × measured response time)`, so slow sites stay slow and fast ones are never hammered.
- **Ceiling:** 300 s; every connector interacts at least every 5 minutes.
- **Yield response:** found new listings → gap ×0.7; nothing new → ×1.25.
- **Errors:** `transient` ×2; `blocked` ×4, and a circuit breaker after 3 in a row (re-probe hourly).
- **Time of day:** scaled by the connector's learned hourly yield profile.
- **Hard cap:** requests per hour per connector.

AI evaluation runs in a worker pool reading a priority queue: hunts
round-robin, cheapest pending stage first. Pause and run-now work globally,
per hunt and per connector.

---

## 7. Pipeline, scoring, statistics

```python
class Component:
    name: str
    requires: set[str]                    # columns / listing fields read
    produces: dict[str, ColumnType]       # columns written (added to hunt_<id>)
    cost: "free" | "api" | "ai" | "vision"
    def run(self, item: Item, ctx: HuntContext) -> Item: ...     # takes and returns the same item
```

- Order = dependencies, then cheapest first. A gate is a `rules` component
  (sets `state = rejected` + reason; `if_unknown`: pass | fail | ask AI).
- Components, mapped from v1:

| Component | Produces | Replaces |
|---|---|---|
| `rules` | `state`, `reject_reason` | goods prefilter, `criteria.prefilter`, location limits, sublet/WG/premium checks |
| `geocode` | `lat`, `lon`, `geo_precision` | `scrape.locate`, `distance.py` |
| `travel` | `<place>_min` | `geo.commute`, `distance_km` |
| `location_report` | provider `context()` fields | `location.py` |
| `comparables` | `market_median`, `market_percentile`, `expected_price` | `market.py` |
| `photo_markers` | a column per photo marker | `images.py` |
| `ai_extract` | a column per marker / custom field | filter questions, extracted fields |
| `ai_judge` | `rating_<criterion>`, `rating_overall`, `fair_value`, `confidence`, `pros`, `cons` | both evaluators |
| `decide` | `rank`, `state` | threshold logic |
| `route` | `notified_at` | Discord notifier |

- **Markers** = custom fields (name, type yes/no|number|choice|text, question,
  source: listing data | alert guarantee | AI text | AI photos).
- **Rank** = `Σ wᵢ · ratingᵢ / Σ wᵢ`. The **calibrator** sets the pass
  threshold to the rank quantile that gave the target passes per day over
  the last 90 days; recomputed daily from stored ratings (no AI calls).
- **Percentile** in the window; **rarity** = `window_days / count(rank ≥ r)`,
  hidden below 30 judged listings.
- **Re-judge all** queues every listing in the hunt; adds judgements, never
  overwrites.

---

## 8. UX

- **Start screen:** the user's hunts as cards (new since last visit, best new
  find, passes today, health).
- **Hunt workspace:** Inbox · Map · Shortlist · Pipeline · Settings.
  - **Inbox and Map:** one generic list and map driven by the hunt's columns
    and display config. Seen/unseen per user; filters generated from columns;
    saved views.
  - **Map:** base map and overlays come from the geo providers covering the
    hunt's areas (OSM everywhere, swisstopo + noise + transit class in CH).
  - **Shortlist:** a board (contacted → viewing → applied → done) with notes.
  - **Pipeline:** component cards with 7-day funnel, rejection reasons and
    cost; the calibrator; Re-judge all.
  - **Detail:** gallery, facts, "why" trace from the latest judgement,
    percentile and rarity.
- **Global:** Activity (action log, connector health, AI spend) and Settings
  (accounts, places, mailbox, Discord, AI key).
- **Mobile:** bottom tabs, full-screen detail with swipe (shortlist / dismiss),
  map with bottom sheet, installable PWA.

---

## 9. Line budget (guidance)

| Area (`src`, non-blank) | v1.2 | Target |
|---|---|---|
| Connectors (scrapers, realestate sources, mail) | 1,900 | 1,300 |
| Intake, entities, scheduler | 1,450 | 900 |
| Geo (distance, geo, location, market) | 900 | 800 |
| Pipeline + AI (ai, evaluators, criteria, images, knowledge) | 2,000 | 1,500 |
| Web routers | 2,350 | 1,300 |
| Frontend JS | 3,480 | 2,000 |
| CSS + templates | 1,000 | 750 |
| DB, config, settings, notifications, main, misc | 2,120 | 1,000 |
| **Total** | **15,200** | **≈ 9,550** |

---

## 10. Stages

Each stage lists: **read** (beyond §0-§1), **build**, **delete**, **out of
scope**, **done when**. Rough `src` deltas are guidance for directive 1.

### Stage 0: Baseline (≈ 0)
- **Build:** commit the current tree as v1.2 (tag `v1.2`); create branch `v3`;
  back up `data/dealcourier.db` to `data/backups/`.
- **Done when:** clean tree on `v3`, tag exists, backup exists.
- **Hand-off (2026-10-10):** tag `v1.2` = commit `c703baa` on `main` (adds this
  roadmap and syncs `uv.lock` to 1.2.1); branch `v3` created from it. DB backed up
  with SQLite's online backup API (app was running) to
  `data/backups/dealcourier-v1.2-20261010.db`: integrity ok, 28,767 listings.
  Baseline: `uv run pytest` green (419 tests); `src` = 15,202 non-blank lines (py/js/css/html).

### Stage 1: Users and ownership (≈ +150)
- **Read:** §2 D1-D2, §3 (`users`, `places`); `web/auth.py`, `mcp_server.py`, `web/mcp_mount.py`, `db/models.py`.
- **Build:** `users` table seeded from `allowed_emails`; `SearchItem.owner_id` (existing hunts → first user); session → current user; every hunt/listing API and MCP tool scoped to the user; per-user MCP token instead of the secret path; `places` table with today's home postcode and hunt anchors migrated.
- **Delete:** the shared `mcp_secret` path mounting.
- **Out of scope:** listing model, UI redesign (minimal UI only: a user badge).
- **Done when:** a test proves user B cannot see or change user A's hunts or listings via API or MCP.

### Stage 2: Connector base (≈ −400)
- **Read:** §4 (connector part); `scrapers/*`, `realestate/sources/*`, `realestate/mailalerts.py`, `tests/test_scrapers.py`, `tests/test_mailalerts.py`.
- **Build:** `connectors/` package with `Connector`, `Query`, `Result`, `Sighting`; port tutti, ricardo, anibis, flatfox, realadvisor, tutti real estate, mailbox (Homegate/ImmoScout24/Comparis parsing stays, behind one `inbox` connector). Each sets `country`. A thin adapter lets the v1 runner call them. One shared contract test runs against every connector's fixtures.
- **Delete:** `scrapers/base.py` (`search_multiple`, `RawListing`), `realestate/sources/base.py`, per-source duplicated helpers (price/rooms parsing lives once).
- **Out of scope:** scheduling, storage changes.
- **Done when:** all connectors pass the contract suite; the app scrapes as before.

### Stage 3: Shared listings, intake, hunt tables (≈ −300)
- **Read:** §3, §4 (intake); `db/models.py`, `db/engine.py`, `realestate/scrape.py`, `realestate/dedupe.py`, `scheduler/runner.py` (`_store_listings`).
- **Build:** new `listings`, `listing_versions`, `events`, `hunt_<id>` tables and the hunt-table manager (create, add column, hide); the intake writer thread (upsert, versions, events, gone detection, entity matching, hunt matching). Migration: v1 `listings` → shared listings + `hunt_<id>` rows carrying verdicts, scores and triage (D5).
- **Delete:** `Listing.search_item_id` ownership, `scrape.store`, `runner._store_listings`, property-only columns on the old table, `dedupe.py` (moved into intake).
- **Out of scope:** pipeline (old evaluators keep working through an adapter reading the new tables).
- **Done when:** a listing matched by two hunts appears in both; migration verified on a DB copy (row counts, 10 spot checks).

### Stage 4: Scheduler and action log (≈ −700)
- **Read:** §6; `scheduler/*`, `settings.py`, `web/routers/scheduler.py`, `web/frontend/static/js/engine.js`.
- **Build:** connector threads with adaptive pacing, fair share per hunt, query generators (term pool via `term_scoring`, areas, mailbox, re-checks incl. Flatfox premium release), `action_log` + daily rollups, pause/run-now at global/hunt/connector level; Engine screen reads the action log.
- **Delete:** the cycle in `runner.py`, `progress.py`, `ScrapeRun*` (summarised into rollups by the migration), the mail poll job, `platform_time_budget_minutes` and per-platform delay settings.
- **Out of scope:** evaluation changes, UI redesign.
- **Done when:** a 24 h run keeps every connector between floor and ceiling, per-hunt shares within ±20 %, no lock errors.

### Stage 5: Geo layer (≈ −100)
- **Read:** §5; `distance.py`, `realestate/geo.py`, `realestate/location.py`, `realestate/market.py`, `scripts/update_postcodes.py`.
- **Build:** `geo/` package: `GeoProvider` interface, registry, global provider (OSM geocoding with cache and rate limit, GeoNames postcodes for enabled countries, OSM-router or estimate travel), CH provider (today's services moved). Places and listings resolve through it. `map_layers()` per provider (used in stage 9).
- **Delete:** `distance.py`, Swiss-only assumptions in geocoding/travel callers.
- **Out of scope:** UI map changes (stage 9), pipeline restructuring.
- **Done when:** a German address geocodes and gets a travel estimate; Swiss listings produce the same location report as before (fixture comparison).

### Stage 6: Pipeline framework, deterministic components (≈ −700)
- **Read:** §7 (component interface, table); `ai/evaluator.py`, `realestate/evaluator.py`, `realestate/criteria.py`, `scheduler/eval_queue.py`.
- **Build:** `pipeline/` with `Component`, dependency ordering, column management, `judgements` table, per-hunt pipeline config; components `rules`, `geocode`, `travel`, `location_report`, `comparables`, `route`. The two v1 AI steps run as one temporary wrapped component.
- **Delete:** goods prefilter, `criteria.py`, `realestate/evaluator.py` orchestration, `eval_queue.py` (replaced by the worker pool).
- **Out of scope:** AI restructuring (stage 7).
- **Done when:** both existing hunts give the same verdicts as before on a recorded sample of 50 listings each.

### Stage 7: AI components and markers (≈ −600)
- **Read:** §7 (markers, ai components); `ai/prompts.py`, `ai/client.py`, `realestate/images.py`, `knowledge/products.py`.
- **Build:** `ai_extract`, `photo_markers`, `ai_judge` (per-criterion ratings + overall); markers as typed custom fields; model and vision model per hunt; one judge prompt template fed by hunt criteria.
- **Delete:** `listing_evaluation` and `property_evaluation` prompts, filter-question and alert-guarantee special cases, the temporary wrapped component, `knowledge/products.py` unless kept as an optional enrichment component.
- **Out of scope:** decide/calibration (stage 8).
- **Done when:** a goods hunt and a flat hunt run on identical components, differing only in configuration.

### Stage 8: Decide, calibration, statistics (≈ +250)
- **Read:** §7 (rank, calibrator, stats).
- **Build:** `decide` with weights; calibrator (target passes/day, daily recompute, on-demand preview); percentile and rarity columns; Re-judge all; minimal API for these (UI in stage 9).
- **Done when:** "3 passes per day" on the flat hunt yields 2-4 per day over a replayed week of stored ratings.

### Stage 9: Hunt workspace UI and map (≈ −2,700)
- **Read:** §8; `web/frontend/*`, `web/routers/*`.
- **Build:** start screen; hunt workspace (Inbox, Map, Shortlist board, Pipeline with calibrator, Settings); generic list/map/detail driven by hunt columns and display config; seen state; saved views; "why" trace; Activity page; country-agnostic map (base and overlays from `map_layers()`); locale/currency formatting; mobile layout; PWA manifest.
- **Delete:** `deals.js`, `homes.js`, `homemap.js`, `hunts.js`, `homehunt.js`, `analytics` page and router, duplicated listing routers (`dashboard.py`/`properties.py` → one hunt-items router).
- **Done when:** every v1 screen's job is covered; usable on a phone; JS + CSS within budget.

### Stage 10: Presets and hunt drafting (≈ −150)
- **Read:** §2 D4; `ai/generation.py`, `web/generation_jobs.py`.
- **Build:** presets "flat", "second-hand item", "job"; "Describe a hunt" drafts a full configuration (components, criteria, markers, generators, places).
- **Delete:** the v1 search-item drafting path and prompt.

### Stage 11: Cleanup (≈ −500)
- **Build/delete:** remove adapters, dead settings and config keys, old tables after a final backup; update README and `docs/real-estate-spec.md` pointers; final line count in the hand-off note.
