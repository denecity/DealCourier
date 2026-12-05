# DealCourier v3: unified core, staged roadmap

Agreed design, written 2026-10-10. **Each stage below is one session.**
A session starts by reading §0 (directives), §1 (project map), the stage's own
section, and only the §2-§8 parts that stage names.

## Status

| Stage |                                              | Status |
| ----- | -------------------------------------------- | ------ |
| 0     | Baseline                                     | ☑     |
| 1     | Users and ownership                          | ☑     |
| 2     | Connector base                               | ☑     |
| 3     | Shared listings, intake, hunt tables         | ☑     |
| 4     | Scheduler and action log                     | ☑     |
| 5     | Geo layer (country-agnostic)                 | ☑     |
| 6     | Pipeline framework, deterministic components | ☑     |
| 7     | AI components and markers                    | ☑     |
| 8     | Decide, calibration, statistics              | ☑     |
| 9     | Hunt workspace UI and map                    | ☑     |
| 10    | Presets and hunt drafting                    | ☑     |
| 11    | Cleanup                                      | ☑     |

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

| #   | Decision                                                                                                                                                                                     |
| --- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| D1  | Users: family and close friends, ≤ 10, Google sign-in, emails added by hand. One shared AI key paid by the owner.                                                                           |
| D2  | Hunts belong to one user (`owner_id`); no sharing yet, but don't assume single-viewer forever.                                                                                             |
| D3  | One SQLite file for everyone, local, single process. Cloudflare D1 kept as an option: no SQLite tricks beyond JSON functions and`ALTER TABLE ADD COLUMN`.                                  |
| D4  | No "kinds" in code. Behaviour comes from hunt configuration; presets ("flat", "second-hand item", "job") only pre-fill it.                                                                   |
| D5  | Never delete listings or judgements (directive 2).                                                                                                                                           |
| D6  | History = normalised results, not source payloads: listing field versions, derived events, every judgement, the triage log. No raw HTML/JSON/email bodies.                                   |
| D7  | Every pipeline output and custom field is a real column in the hunt's own table.                                                                                                             |
| D8  | AI judges each of the hunt's criteria plus an overall rating; the user weights them (overall is one criterion); the pass threshold is calibrated to a target number of passes per day.       |
| D9  | Model per hunt (text model; separate vision model if photo markers are used).                                                                                                                |
| D10 | Never re-judge automatically; settings changes apply to new listings; a Re-judge all button per hunt.                                                                                        |
| D11 | Per-listing percentile and rarity ("one this good every N days") over a rolling 90-day window.                                                                                               |
| D12 | All connectors extend one base class with one contract (smallest common denominator).                                                                                                        |
| D13 | One thread per connector, continuous, adaptive pacing; one DB writer thread; AI evaluation in its own workers.                                                                               |
| D14 | Fair share per hunt within each connector's budget.                                                                                                                                          |
| D15 | Action log: 30 days in full, then daily per-hunt/per-connector summaries kept forever.                                                                                                       |
| D16 | Mobile: responsive, installable web app (PWA). Alerts were on Discord until 2026-10-20; now web push to the devices of whoever switched on a hunt's Alert me, through a service worker that only shows and opens them (`notifications/push.py`, `/sw.js`). |
| D17 | Small incremental stages, one session each (directive 3).                                                                                                                                    |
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
  labelled distance-based estimate. Base map: OSM/CARTO tiles. Some aerial provider must also be included.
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

| Component           | Produces                                                                                       | Replaces                                                                          |
| ------------------- | ---------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| `rules`           | `state`, `reject_reason`                                                                   | goods prefilter,`criteria.prefilter`, location limits, sublet/WG/premium checks |
| `geocode`         | `lat`, `lon`, `geo_precision`                                                            | `scrape.locate`, `distance.py`                                                |
| `travel`          | `<place>_min`                                                                                | `geo.commute`, `distance_km`                                                  |
| `location_report` | provider`context()` fields                                                                   | `location.py`                                                                   |
| `comparables`     | `market_median`, `market_percentile`, `expected_price`                                   | `market.py`                                                                     |
| `photo_markers`   | a column per photo marker                                                                      | `images.py`                                                                     |
| `ai_extract`      | a column per marker / custom field                                                             | filter questions, extracted fields                                                |
| `ai_judge`        | `rating_<criterion>`, `rating_overall`, `fair_value`, `confidence`, `pros`, `cons` | both evaluators                                                                   |
| `decide`          | `rank`, `state`                                                                            | threshold logic                                                                   |
| `route`           | `notified_at`                                                                                | web push to the hunt's followers' devices                                         |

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

| Area (`src`, non-blank)                                   | v1.2             | Target             |
| ----------------------------------------------------------- | ---------------- | ------------------ |
| Connectors (scrapers, realestate sources, mail)             | 1,900            | 1,300              |
| Intake, entities, scheduler                                 | 1,450            | 900                |
| Geo (distance, geo, location, market)                       | 900              | 800                |
| Pipeline + AI (ai, evaluators, criteria, images, knowledge) | 2,000            | 1,500              |
| Web routers                                                 | 2,350            | 1,300              |
| Frontend JS                                                 | 3,480            | 2,000              |
| CSS + templates                                             | 1,000            | 750                |
| DB, config, settings, notifications, main, misc             | 2,120            | 1,000              |
| **Total**                                             | **15,200** | **≈ 9,550** |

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
- **Hand-off (2026-10-10):** new `users.py` holds every scoping rule (`listings_of`, `own_hunt`,
  `own_listing`), user sync from `allowed_emails` (first = admin; runs at every `init_db`, idempotent)
  and places. Routes take `user_id = Depends(auth.current_user_id)`, set by the gate (anonymous
  localhost = admin); global settings, prompts, logs and scheduler writes need the admin. MCP lives at
  `/mcp/<token>`, one hashed token per user (badge → "MCP link"); the v1 `mcp_secret` became the
  admin's token, so the existing connector URL still works. Home is a `places` row (Settings edits it
  per user), and hunt anchors are stored as `{place_id, max_minutes, weight}` and expanded by
  `Criteria.from_dict`. Hunt-less v1 listings (450, deleted hunts) are shown to the admin only.
  Removed: `GET /api/config` (leaked secrets) and `DELETE /api/listings` (D5). Migration checked on a
  DB copy: 9 hunts owned, 5 places, 28,767 listings intact. Still global, for later stages: the Discord
  webhook (non-admin passes go to the admin's channel unless the hunt has its own), saved Deals/Homes
  filters, theme, the price heat map. `src` = 15,564 (+362, budget +150): about 40 endpoints each
  gained an ownership check, and `users.py` is 190 lines.

### Stage 2: Connector base (≈ −400)

- **Read:** §4 (connector part); `scrapers/*`, `realestate/sources/*`, `realestate/mailalerts.py`, `tests/test_scrapers.py`, `tests/test_mailalerts.py`.
- **Build:** `connectors/` package with `Connector`, `Query`, `Result`, `Sighting`; port tutti, ricardo, anibis, flatfox, realadvisor, tutti real estate, mailbox (Homegate/ImmoScout24/Comparis parsing stays, behind one `inbox` connector). Each sets `country`. A thin adapter lets the v1 runner call them. One shared contract test runs against every connector's fixtures.
- **Delete:** `scrapers/base.py` (`search_multiple`, `RawListing`), `realestate/sources/base.py`, per-source duplicated helpers (price/rooms parsing lives once).
- **Out of scope:** scheduling, storage changes.
- **Done when:** all connectors pass the contract suite; the app scrapes as before.
- **Hand-off (2026-10-10):** `connectors/` holds the §4 contract (`base.py`: `Connector`, `Query`,
  `Result`, `Sighting`, the one HTTP `_get` with the gap and error classes, the drift check, and the
  only price/rooms/area/classify parsers) and six connectors: `tutti` (`text` + `area`; `anibis`
  subclasses it, same GraphQL nodes), `ricardo`, `flatfox`, `realadvisor`, `mailbox` (`inbox`,
  reports sightings as homegate/immoscout24/comparis). Two additions to the §4 contract: `Result.seconds`
  (request time without the gap, for term scoring now and `action_log.duration_ms` later) and
  `Result.cursor` (the mailbox's UID watermark, so the connector stays DB-free; `mailalerts.poll` keeps it
  in settings). Area queries carry `known_ids` in `filters`. Attributes conventions: `category`, `seller`,
  `listed_at`/`auction_end_at` (ISO text), `has_buy_now`, `thumbnail`, homes add `offer_type`, `rooms`,
  `living_area_m2` and the v1 property-detail keys. `connectors/v1.py` is the adapter (Sighting → v1
  `Listing`, `area_query`) used by `runner._scrape_marketplace` (which absorbed `search_multiple` and its
  term log), `scrape.store/scrape_platform` and `mailalerts.ingest`; delete it in stage 3. Connectors
  still read `<name>_delay_seconds` as `min_gap` until stage 4. RealAdvisor's slug cache is now
  in-process (was the DB geo cache): a restart re-probes each area once. Contract suite:
  `tests/test_connectors.py` over `tests/fixtures/connectors/` (+ mail fixtures); every connector also
  checked live once (all answered). `src` = 15,047 (−517).

### Stage 3: Shared listings, intake, hunt tables (≈ −300)

- **Read:** §3, §4 (intake); `db/models.py`, `db/engine.py`, `realestate/scrape.py`, `realestate/dedupe.py`, `scheduler/runner.py` (`_store_listings`).
- **Build:** new `listings`, `listing_versions`, `events`, `hunt_<id>` tables and the hunt-table manager (create, add column, hide); the intake writer thread (upsert, versions, events, gone detection, entity matching, hunt matching). Migration: v1 `listings` → shared listings + `hunt_<id>` rows carrying verdicts, scores and triage (D5).
- **Delete:** `Listing.search_item_id` ownership, `scrape.store`, `runner._store_listings`, property-only columns on the old table, `dedupe.py` (moved into intake).
- **Out of scope:** pipeline (old evaluators keep working through an adapter reading the new tables).
- **Done when:** a listing matched by two hunts appears in both; migration verified on a DB copy (row counts, 10 spot checks).
- **Hand-off (2026-10-10):** `listings` is now the shared §3 table (+ `listing_versions`, `events`);
  each hunt has `hunt_<id>` (`db/hunts.py`: create/add_column/hide/drop, created and dropped by
  SearchItem ORM events, hidden columns in the new `search_items.config`). Hunt rows carry the §3
  base columns plus the v1 verdict columns; `state` is new|rejected|failed|passed and v1's
  `evaluated`/`passed_filters`/`notified`/`shortlisted` are derived from it. `intake.py` is the one
  writer thread (`submit(Batch)` → future of {hunt: new ids}; it also queues evaluation): upsert with
  versions and new/price/text/gone/back events (empty values never overwrite), `locate` (moved from
  scrape.py), entities (SMG id, spot, photo; `entity_id` = displayed member, a `from_email` copy steps
  aside), hunt matching (asking hunt + for `area`/`inbox` answers every enabled hunt whose areas,
  source and offer/category cover it). Gone detection needed a contract addition: `Result.present`
  (all ids in scope; flatfox sets it unless a pin list hit the cap). The eval queue carries
  (hunt, listing) pairs. The v1 adapter is `hunts.items()` (a union subquery with v1 column names,
  used by the routers) and `hunts.Item` (evaluators, alerts, triage; `commit()` writes hunt columns,
  `add_facts()` writes extracted facts to the shared listing); `/listings/{id}/triage` takes an
  optional `hunt_id` (else every hunt of yours that has it). Migration (`hunts.migrate_v1`, runs once
  at startup): v1 table renamed `listings_v1` and kept for stage 11; ids preserved; verified on a
  copy: 28,767 listings, 28,317 hunt rows = v1 per hunt, states/triage/notified counts equal per hunt,
  19 duplicates → 18 entities, 10 spot checks equal through the adapter, API counts equal v1. The 450
  listings of deleted hunts are stored but in no hunt (their v1 verdicts stay in `listings_v1`).
  Behaviour changes: an alert-email price change is recorded (version + event) but no longer re-judges
  (D10); text answers only match the asking hunt; deleting a hunt drops its table. Deleted:
  `connectors/v1.py`, `realestate/dedupe.py`, `scrape.store/locate`, `runner._store_listings` and the
  `seen` sets, the v1 backfill scripts (`backfill_relevance`, `recompute_distances`,
  `backfill_flatfox_priority`) and `test_backfill.py`. Pre-stage DB backup:
  `data/backups/dealcourier-pre-stage3-20261010.db`; the real DB migrates on the next app start.
  `src` = 15,268 (+221, budget −300): the v1 adapter + one-off migration are ~200 lines of
  `db/hunts.py` and go in stages 6-11; intake (318) absorbed dedupe, locate and storage (~330).

### Stage 4: Scheduler and action log (≈ −700)

- **Read:** §6; `scheduler/*`, `settings.py`, `web/routers/scheduler.py`, `web/frontend/static/js/engine.js`.
- **Build:** connector threads with adaptive pacing, fair share per hunt, query generators (term pool via `term_scoring`, areas, mailbox, re-checks incl. Flatfox premium release), `action_log` + daily rollups, pause/run-now at global/hunt/connector level; Engine screen reads the action log.
- **Delete:** the cycle in `runner.py`, `progress.py`, `ScrapeRun*` (summarised into rollups by the migration), the mail poll job, `platform_time_budget_minutes` and per-platform delay settings.
- **Out of scope:** evaluation changes, UI redesign.
- **Done when:** a 24 h run keeps every connector between floor and ceiling, per-hunt shares within ±20 %, no lock errors.
- **Hand-off (2026-10-10):** `scheduler/runner.py` is now one `Worker` thread per connector plus a
  housekeeping thread (APScheduler dependency removed). Pacing per §6: `next_gap` (yield ×0.7/×1.25,
  errors ×2/×4), floor `max(min_gap, 2 × response)`, ceiling 300 s, breaker after 3 blocked (hourly
  probe), UTC hour-of-day factor from 14 days of `action_log`, `max_per_hour` cap. `min_gap` and
  `max_per_hour` are connector class attributes (ricardo 30 s/90, realadvisor 6 s/60, mailbox 60 s/60,
  others 2 s); the `*_delay_seconds`, `platform_time_budget_minutes`, `parallel_platforms`,
  `scrape_interval_minutes` and `mail_alert_poll_minutes` keys are gone. Fair share is fair queuing (least
  served hunt next; a new or re-enabled hunt joins at the lowest count, not zero). Generators: text =
  one term per query by Thompson sampling (`term_scoring.pick`; the three trimming/exploration knobs and
  their columns are dropped, `decay`/`min_observations` stay), scored once the query's listings are judged
  (`Worker.settle`, ≤ 30 min); area = the hunt's least recently asked area; inbox = `mailalerts.poll`;
  Flatfox premium release runs in housekeeping. Not built: re-checking shortlisted listings, because no
  connector answers `ids` queries yet. `action_log` (+ `action_rollups`, daily per connector/hunt, rolled
  up once per complete day, full rows pruned after 30 days); the migration folded 1,546 v1 scrape runs
  into rollups (totals equal on a DB copy) and dropped `scrape_runs*`. Pause/run-now: global (persisted),
  per connector (`run_now(connector=)`; pause = its shop toggles), per hunt (`POST /scheduler/hunts/{id}/run`; hunt pause stays the hunt's enabled switch). Engine screen = connector table
  + action log; `/api/actions` and the status are scoped to the user's hunts. Hunt list "new" = matched in
    the last 24 h. Verified: the 24 h criterion as a simulated-clock test (`test_a_day_of_pacing_…`), plus
    a 5-minute live run on a DB copy (tutti 6/6/6 across three hunts, no lock errors); a real 24 h run is
    for the owner to watch on the Engine screen. `src` = 14,578 (−690).

### Stage 5: Geo layer (≈ −100)

- **Read:** §5; `distance.py`, `realestate/geo.py`, `realestate/location.py`, `realestate/market.py`, `scripts/update_postcodes.py`.
- **Build:** `geo/` package: `GeoProvider` interface, registry, global provider (OSM geocoding with cache and rate limit, GeoNames postcodes for enabled countries, OSM-router or estimate travel), CH provider (today's services moved). Places and listings resolve through it. `map_layers()` per provider (used in stage 9).
- **Delete:** `distance.py`, Swiss-only assumptions in geocoding/travel callers.
- **Out of scope:** UI map changes (stage 9), pipeline restructuring.
- **Done when:** a German address geocodes and gets a travel estimate; Swiss listings produce the same location report as before (fixture comparison).
- **Hand-off (2026-10-11):** `geo/` = `base.py` (`GeoProvider`, the geo cache + per-host throttle,
  `haversine_km`), `world.py` (global: GeoNames postcodes, CH + LI bundled in `data/postcodes/`, any
  other country downloaded on first use into `<database dir>/postcodes/`; Photon geocoding and
  autocomplete, since Nominatim forbids autocomplete; FOSSGIS OSRM car/bike/walk; labelled estimates
  otherwise, and for transit; Overpass amenities; OSM/CARTO/Esri aerial layers), `ch.py` (v1
  `realestate/geo.py` moved: geo.admin, transport.opendata, noise, öV class, GWR, swisstopo/WMS layers;
  covers CH and LI, so a "CH" code is looked up in both tables). Callers use only `geo.*` in
  `__init__.py`: `geocode`, `search`, `postcode`, `place`, `nearest_postcode`, `resolve` (typed
  postcode or address), `travel`, `context`, `map_layers(countries)` (not served yet: stage 9).
  Deviations from §5: `travel` returns `{minutes, mode, straight_km, [transfers…, estimated]}`, not
  bare minutes; `context` takes the precision (no noise at a postcode centroid); `geocode` is not
  chained (a country provider's miss is an answer; chaining would double every miss); postcodes are
  registry-level over a provider's countries. Callers: `intake.locate` uses the sighting's country;
  hunt items expose `country`; `build_report(…, country=)`. `distance.py` deleted, and with it the
  Zurich HB default: `users.home()` = own Home, else the admin's, else None (distance None). Settings
  Home takes a postcode or an address in any country and stores its country; hunt-editor autocomplete
  uses the provider of the user's home country; new anchors keep the search result's country (no
  "CH" default). Verified: `tests/fixtures/geo/ch_reports.json` recorded from v1 `location.py`
  (`test_geo.py` replaces `test_distance.py`); 12 real stored reports rebuilt equal on a DB copy;
  live: a Berlin address geocodes, gets routed car/bike/walk and an estimated transit time, DE
  postcodes download. No schema change. `.gitignore`'s `data/` also hid `src/dealcourier/data/`, so
  the "bundled" v1 postcode CSV was never committed; now `/data/`. Still Swiss for stage 7: prompt wording, `market.py` bounds,
  the noise-limit line in `report_text` (only printed when the CH provider filled noise). `src` =
  14,735 (+157, budget −100): the global provider is new (~255 lines); `ch.py` + `base.py` replaced
  `distance.py` + `realestate/geo.py` about 1:1.

### Stage 6: Pipeline framework, deterministic components (≈ −700)

- **Read:** §7 (component interface, table); `ai/evaluator.py`, `realestate/evaluator.py`, `realestate/criteria.py`, `scheduler/eval_queue.py`.
- **Build:** `pipeline/` with `Component`, dependency ordering, column management, `judgements` table, per-hunt pipeline config; components `rules`, `geocode`, `travel`, `location_report`, `comparables`, `route`. The two v1 AI steps run as one temporary wrapped component.
- **Delete:** goods prefilter, `criteria.py`, `realestate/evaluator.py` orchestration, `eval_queue.py` (replaced by the worker pool).
- **Out of scope:** AI restructuring (stage 7).
- **Done when:** both existing hunts give the same verdicts as before on a recorded sample of 50 listings each.
- **Hand-off (2026-10-11):** `pipeline/__init__.py` = the §7 `Component` (+ `final`: still runs once
  the state is decided, i.e. `route`; + `columns(ctx)` for per-hunt outputs), `order` (producers first,
  then cheapest, ties keep the configured order), `context` (adds every produced column to `hunt_<id>`),
  `run` and the worker pool that replaced `eval_queue`: a listing runs in two phases split at the first
  ai/vision component; hunts take turns within a phase and all queued cheap phases go before any AI
  phase. Each decision adds a `judgements` row (all outputs, `pipeline_version` = crc32 of the judging
  settings, `model` when an AI step ran; `cost_usd` NULL, the client reports no usage). `config.py` =
  v1 `criteria.py`'s `Criteria`/`Area`/`Anchor` + `components(hunt)` (`config["components"]`, else
  derived from whether the hunt has `property_criteria`: stage 10's presets should write the list) +
  `rules(hunt)`, the gates as data (`{check, …params, if_unknown}`). `rules.py`: one `Rules` class run
  twice (`rules`, `location_rules`), with every v1 check; `PRIORITY_REASON` lives here. `components.py`:
  `geocode` (distance from the owner's home, moved out of intake; locating stays in `intake.locate`),
  `location_report` (`location.build_report` no longer does commutes), `travel` (`location.commutes`;
  trips stay in `geo_report` for the v1 screens and limits, plus a `<place>_min` column per anchor, ASCII
  slug), `comparables` (+ `market_median`, `market_percentile`, `expected_price`), `route` (Discord on
  pass). `v1_judge.py` is the temporary wrapper: both v1 AI steps incl. photo dedupe, vision and the
  post-AI thresholds; stage 7 deletes it. Schema: `judgements` (deleted with the hunt in `hunts.drop`),
  hunt column `reject_reason` (backfilled from "Prefiltered: …"; rules still write `eval_reasoning`
  for the v1 screens; `release_priority` matches `reject_reason`). `hunts.load` also reads columns
  components added, and `Item` may write them. Behaviour changes: goods reject reasons share the flat
  wording ("price 1800 above 1500", "distance 64 km beyond 60 km", "free or no price");
  `distance_km` is set by the pipeline, not intake; comparables run before the location report
  (cheapest first); eval-all no longer waits to notify (route alerts as each passes). Deleted:
  `ai/evaluator.py`, `realestate/evaluator.py`, `realestate/criteria.py`, `scheduler/eval_queue.py`,
  `discord.send_notifications_for_passed`, `hunts.load_all`. Verified with `scripts/replay_verdicts.py`
  (50 listings each of hunt 8, goods, and hunt 9, flat, on a DB copy; model answers rebuilt from stored
  outputs, geo and photos stubbed): 100/100 identical state, value, factor, score, confidence and
  filter answers against v1 code (`data/backups/verdicts-v1-stage6.json`); only goods reason wording
  differs. Migration on a copy: listings and per-hunt state counts equal, no rejected row without a
  reason. Live on a copy: the app ran 4 min cleanly; the pool judged 6 real flats with the real model.
  Pre-stage backup `data/backups/dealcourier-pre-stage6-20261011.db`; the real DB migrates on next
  start. `src` = 14,753 (+18, budget −700): `pipeline/` is 876 lines, of which `v1_judge` (285) is moved
  AI code stage 7 replaces and the framework (ordering, columns, judgements, two-phase pool, ~180)
  replaced `eval_queue` (~70); the deleted orchestration was less duplicated than estimated. Known
  flake from stage 4: `test_a_day_of_pacing_…` uses the unseeded global `random` for jitter and
  occasionally misses the ±20 % share.

### Stage 7: AI components and markers (≈ −600)

- **Read:** §7 (markers, ai components); `ai/prompts.py`, `ai/client.py`, `realestate/images.py`, `knowledge/products.py`.
- **Build:** `ai_extract`, `photo_markers`, `ai_judge` (per-criterion ratings + overall); markers as typed custom fields; model and vision model per hunt; one judge prompt template fed by hunt criteria.
- **Delete:** `listing_evaluation` and `property_evaluation` prompts, filter-question and alert-guarantee special cases, the temporary wrapped component, `knowledge/products.py` unless kept as an optional enrichment component.
- **Out of scope:** decide/calibration (stage 8).
- **Done when:** a goods hunt and a flat hunt run on identical components, differing only in configuration.
- **Hand-off (2026-10-11):** `pipeline/ai.py` = `ai_extract` (relevance + text markers, one cheap call
  with the knowledge base as cached prefix), `photo_markers` (cover dhash + photo dedupe, then one vision
  call for photo markers and text markers still open), `ai_judge` (fair value, `rating_<criterion>` +
  `rating_overall`, pros/cons; one generic prompt fed by `wants()`, a generic facts block from the
  listing's attributes, and sections for answers/photos/location/market). Prompts `listing_extract`,
  `listing_judge`, `photo_markers` replace the three v1 ones (non-customized v1 rows deleted at seed).
  Markers (`config.markers`): `{name, type yes/no|number|choice|text, question, sources ⊆ listing|alert|
  text|photos, choices, require}`; a hunt column each, except `listing` facts, which go to the shared
  listing (rooms, area, floor, available_from, address). Ratings (`config.ratings`, weights for stage 8).
  Both come from `config["markers"]`/`["ratings"]` (writable via `PUT /search-items`), else are derived
  from v1 fields: filter questions → `filter_1..n`, features → required yes/no with alert+photo sources,
  image_analysis → v1's photo questions (`view` renamed `outlook`, `red_flags` is text). Gates on answers
  are two more `Rules` instances: `marker_rules` (relevance for hunts with places, required markers
  answered no → `failed`, before photos and the judge are paid for) and `thresholds` (size, rating ≥
  min_score, value factor, profit; sets `passed`; stage 8's `decide` replaces it). Owner's rule: an
  unknown answer always passes (v1 flats failed on missing evidence). `config["rules"]` may override the
  derived gates. A component returning None (model unreachable) leaves the listing `new`, unrecorded.
  `search_items.model`/`vision_model` (D9; migration adds both; hunt editors have the fields;
  `config.models`); judgements record the hunt's model. v1 screen mirrors kept until stage 9: `score` =
  `rating_overall`, `components` = pros, `filter_results` = yes/no answers. Market comparables filter by
  currency and use a relative outlier cut (factor 4 around the median) instead of Swiss CHF bounds (heat
  map too); noise/ÖV guidance moved from the flat prompt into `report_text` (geo fixture text updated).
  Deleted: `v1_judge.py`, `knowledge/` + `Product` model + `/products` endpoints (table kept for stage 11),
  `images.analyse/analysis_text/cover_hash`, `scripts/replay_verdicts.py`. The judge never sees the asking
  price (owner's rule, as v1's goods call): `facts_text(priced=False)` drops the price line, price
  history and `price*`/`rent*` attributes, `wants` drops the budget, `market_text(asking=False)` the
  "it asks" line; value for money is `value_factor` = blind fair value / price, so derived ratings are
  price-free (flats: location, home; goods: match, condition; plus overall). Ad text can still state
  a price. A fair value of 0 is an answer (worth nothing), so the value-factor gate fails it (an empty
  listing once passed every gate). Live check on a DB copy (real models, recent judged listings, blind
  judge): furniture hunt 8, 9 of 10 verdicts as v1 (one v1 pass fails on profit); flat hunt 9, 3 of 3.
  Before the judge went blind it was 7 of 10 on goods: seeing the price anchored its valuations. Cost: two text calls per listing reaching the model
  (extract is small; an explicit no skips vision and the judge). Pre-stage backup
  `data/backups/dealcourier-pre-stage7-20261011.db`. `src` = 14,686 (−67, budget −600): the generic
  prompts are nearly as long as v1's, the derived default markers/ratings (~50 lines, stage 10 presets
  take them) and `wants()`/facts replaced the flat-only code about 1:1.

### Stage 8: Decide, calibration, statistics (≈ +250)

- **Read:** §7 (rank, calibrator, stats).
- **Build:** `decide` with weights; calibrator (target passes/day, daily recompute, on-demand preview); percentile and rarity columns; Re-judge all; minimal API for these (UI in stage 9).
- **Done when:** "3 passes per day" on the flat hunt yields 2-4 per day over a replayed week of stored ratings.
- **Hand-off (2026-10-11):** `pipeline/decide.py`: the `decide` component (replaces `thresholds`;
  `Rules` lost `passes` and the `rating` check) runs the decide gates (size, value factor, profit;
  the `rules` key is now `decide`), then `rank` = weighted mean of the ratings given (v1 rows: `score`
  as overall), percentile and `rarity_days` (new base column, None below 30 ranked), and passes when
  rank ≥ `threshold(hunt)`; unranked passes. Settings: `config["decide"]` = `{target_per_day,
  min_rank}` (`config.passing`; min_rank defaults to a placed hunt's `min_score`, now compared with the
  rank, so its verdicts shift slightly: rank averages location/home/overall); `overall`'s weight is a
  `{"name": "overall", "weight"}` entry in `config["ratings"]` (`config.weights`). Calibrator: window =
  last 90 days of ranks the rank alone decided (passed, or failed with `reject_reason` "rank …"),
  **minus the hunt's first day** (the first sweep is the market's stock, not a day's flow); threshold
  = halfway between the k-th and k+1-th rank, k = target × days, none below 10 ranked (min_rank
  applies). Stored in `config["calibration"]` (excluded from `version`), daily from housekeeping and on
  any `decide` PUT. API: `GET /search-items/{id}/calibration?target=&days=` (threshold now + per-day
  replay, each day calibrated on what came before), `POST /search-items/{id}/rejudge` (all judged rows
  → new, trips and distance cleared, judgements kept; `pipeline.quiet` keeps re-judged passes from
  alerting, in memory only); `_item_to_dict` adds `weights`, `decide`, `threshold`, `calibration`.
  Migration: `rank = score` for judged v1 rows when `rarity_days` is first added. Done-criterion:
  shown on a seeded synthetic month (`test_decide.py`, mean 2-4/day over the replayed week). The real
  flat hunt cannot show it yet: it is 6 days old, ~5 listings/day reach the judge, and only 2 days are
  replayable (target 3 → 3 and 1 passes); re-check with the preview after a few weeks. No target is set
  on any real hunt. `src` = 14,907 (+221, budget +250).

### Stage 9: Hunt workspace UI and map (≈ −2,700)

- **Read:** §8; `web/frontend/*`, `web/routers/*`.
- **Build:** start screen; hunt workspace (Inbox, Map, Shortlist board, Pipeline with calibrator, Settings); generic list/map/detail driven by hunt columns and display config; seen state; saved views; "why" trace; Activity page; country-agnostic map (base and overlays from `map_layers()`); locale/currency formatting; mobile layout; PWA manifest.
- **Delete:** `deals.js`, `homes.js`, `homemap.js`, `hunts.js`, `homehunt.js`, `analytics` page and router, duplicated listing routers (`dashboard.py`/`properties.py` → one hunt-items router).
- **Done when:** every v1 screen's job is covered; usable on a phone; JS + CSS within budget.
- **Hand-off (2026-10-11):** one router, `web/routers/hunts.py`, replaced `dashboard.py`, `properties.py`,
  `analytics.py` and the old `hunts.py`: start cards (`GET /hunts`: unseen passes, the best of them, passes in
  24 h, health), `GET /hunts/{id}/items` (generic: columns = every number/bool/text column of `hunt_<id>`
  plus the hunt's `listing` number markers from attributes; `show=` states incl. `near`, `q`, `unseen`,
  `min.<col>`/`max.<col>`/`is.<col>`, any sort; `points=true` = map points + `geo.map_layers` of the
  rows' countries + areas/anchors), `GET /hunts/{id}/items/{lid}` (listing, row, events, entity members,
  last 3 judgements, triage log), `POST …/rejudge` (one listing; `decide.rejudge_all` takes ids),
  `GET /hunts/{id}/pipeline` (7-day per-component reached/filled/stopped + grouped reasons, AI calls and
  cost, 14 daily bars), `GET /hunts/{id}/heat`. Triage stays `POST /listings/{id}/triage?hunt_id=` and
  gained `seen`, `stage`, `note`; every action is a `triage_log` row (new table). Schema: hunt base
  columns `stage` (board: contacted/viewing/applied/done) and `rejected_by` (the deciding component,
  set by `rules.reject`; older rows count as "unrecorded" in the funnel); when `stage` is first added,
  every existing row is marked seen, so "new" starts at the upgrade. `config["display"]` (row columns)
  and `config["views"]` (saved filters) via `PUT /search-items` (`UNJUDGED`: not in the version);
  `_item_to_dict` adds `display`, `views`, `components`, `sources_allowed`, `has_webhook`. `/actions`
  adds `ai_7d`; settings gained `/places` (list/add/delete unused), `api_key` (write-only `secret` field
  type) and `allowed_emails`; the server-side Deals/Homes filters are gone. Frontend (hash routes
  `#/`, `#/hunt/<id>/<tab>`, `#/activity`, `#/settings`): `utils`, `start` (cards, Describe-a-hunt
  drafts), `workspace` (Inbox list from columns, filters generated from columns, saved views, detail
  with gallery/hero/why trace/facts/location/market/history/notes, J/K/S/D/U keys, swipe on a phone,
  Shortlist board), `map` (Leaflet from layer specs; swisstopo grey where CH covers, else OSM; mini map;
  area editor), `pipeline` (components, calibrator + replay preview, Re-judge all, terms), `huntsettings`
  (one spec-driven form; markers and ratings/weights editors; row columns; sources; new hunt), `activity`
  (Engine + AI spend + admin live log), `settings` (account/MCP link, places, Discord, mailbox, shops,
  config). Phone: bottom tabs, full-screen detail, bottom sheet over the map; PWA manifest at
  `/manifest.webmanifest` + `static/icon.svg` (no service worker). Prices via `Intl` in the listing's
  currency. Deleted: `deals.js`, `homes.js`, `homemap.js`, `hunts.js`, `homehunt.js`, `charts.js`,
  `core.js`, `rail.js`, `main.js`, `engine.js` (→ `activity.js`), the three routers, `test_analytics.py`,
  `settings` deal/home filter keys, the CARTO base layer (now needs an API key). Tests: API tests moved
  to the new routes; `test_frontend_assets` now checks script order, `node --check`, that every inline
  handler names a defined function, typed fields never repaint, and the debounced-save capture. Still
  hunt-kind-shaped, for stage 10: the settings form shows place criteria or item thresholds by whether
  the hunt has `property_criteria`, and `sources_allowed` follows `kind`. Verified on a DB copy (app
  paused, Discord and mailbox off): migration kept every hunt's states/shortlists/dismissals, all tabs,
  triage, board, save round-trip, map (490 points) and phone layout checked in the browser. Pre-stage
  backup `data/backups/dealcourier-pre-stage9-20261011.db`. The app running on :8000 still runs code from
  before stage 6 (no `judgements` rows exist): restart it to pick up stages 6-9. `src` = 12,342
  (−2,565, budget −2,700); JS 1,901 (2,000), CSS + template 581 (750); routers 1,683 (1,300: `search_items`
  and `settings` were not in this stage's delete list).

### Stage 10: Presets and hunt drafting (≈ −150)

- **Read:** §2 D4; `ai/generation.py`, `web/generation_jobs.py`.
- **Build:** presets "flat", "second-hand item", "job"; "Describe a hunt" drafts a full configuration (components, criteria, markers, generators, places).
- **Delete:** the v1 search-item drafting path and prompt.
- **Hand-off (2026-10-11):** `pipeline/presets.py` holds `flat`, `item`, `job` (fields + config) and took
  the derived defaults from `pipeline/config.py`, which now only *reads* `config["generators"]`,
  `["components"]`, `["markers"]`, `["ratings"]` (no derivation left). Generators (§4) are new config:
  `areas` (place queries, alert emails) or `terms` (term pool); the runner picks a connector's query by
  them (`Worker.generator`), rules are the place rules iff `areas`, `sources_allowed` =
  `presets.sources(generators)`; nothing reads `kind` except the v1 adapter (`hunts.items`; create still
  writes it, stage 11 drops both). `presets.fill(hunt)` writes what a hunt's v1 fields imply (filter
  questions, must-haves, photo analysis → markers); it runs once at startup (`engine._fill_hunt_configs`,
  raw rows) and on any insert without a config (`before_insert`). Verified on a DB copy: all 9 real hunts
  get identical markers, ratings, weights, components, rules and pass settings to the stage-9
  derivation (pipeline_version changes once: the config is now stored). `POST /search-items` takes
  `preset` (+ `markers`, `ratings`, `decide`); fields not given take the preset's; `custom_filters` (MCP)
  become `filter_1..n` markers at write time, on create and update. `GET /search-items/presets`.
  Job = terms on tutti/anibis (no job-board connector exists), `include_free` (no price), anchors without
  areas: `travel` no longer needs a location report, and a non-area hunt with anchors gets the
  `commutes` gate; `wants()` leaves offer/kind out without areas and no longer prints `features`
  (markers carry must-haves). Drafting: prompt `hunt_drafting` (model chain unchanged:
  `search_item_model`; `search_item_generation` retired) sees the presets with their markers, the
  sources, the user's country and saved places; `generation.hunt_fields` clamps the answer onto the
  picked preset: sources it can use, `Criteria` keys, areas/places geocoded via `geo.resolve` (saved
  places matched by label, so no duplicate place), markers validated and merged over the preset's
  (photos dropped where nothing looks), ratings, `target_per_day`. Components and generators come
  from the preset, not the model. UI: New hunt lists the presets; Settings shows place criteria by
  `areas`, the Where card for any hunt with criteria (areas only with `areas`); the Must have and
  "Look at the photos" controls are gone (the Markers card does both). Live: real-model drafts of a
  flat, an item and a job on a copy all valid (flat 16 s, item 41 s with a 3.9 k-char knowledge base);
  New hunt → Job → add a place, and the flat's settings, checked in the browser on a paused copy.
  Pre-stage backup `data/backups/dealcourier-pre-stage10-20261011.db`; the real DB migrates on next
  start. 427 tests. `src` = 12,476 (+134, budget −150): the v1 drafter (~230 lines with its prompt) was
  replaced about 1:1 by one that also places areas/anchors and drafts markers and ratings, and the
  presets (~150, incl. the new job preset and the v1→config fill) are more than the derivation they
  replaced (~70). README still describes the v1 Search Config modal: stage 11.

### Stage 11: Cleanup (≈ −500)

- **Build/delete:** remove adapters, dead settings and config keys, old tables after a final backup; update README and `docs/real-estate-spec.md` pointers; final line count in the hand-off note.
- **Hand-off (2026-10-11):** the v1 adapter is gone: `hunts.items()` (the union with v1 column names),
  `split_v1`/`insert_v1`/`migrate_v1` and `Item`'s v1 surface. `hunts.Item` is now the listing under its
  own names (`source`, `text`, `lat`/`lon`, `place`, `images`, `entity_id`, `hunt_id`), its attributes
  read like fields (`item.rooms`, `item.offer_type`), then the hunt's columns; anything neither has reads
  None, only hunt columns can be set, and `hunts.load` reads one listing + one row. Callers moved:
  pipeline, rules (attributes, `entity_id` for duplicates; `has_buy_now` missing = buyable), AI facts,
  market, Discord (rank, currency, `offer_type` = home line), triage, users (`own_items` loads per
  hunt; `items_of` gone), settings (pending alerts, eval-all per hunt table). Hunt base columns are §3's
  plus `search_term`, `is_relevant`, `relevance_reason` (term scoring and health read them generically);
  every other output is added by its component (`pipeline.run` defaults them on the loaded item). No
  more v1 mirrors: `score`, `components`, `component_values` are not written; `reject()` no longer
  writes `eval_reasoning` ("Prefiltered: …"); `rank()` has no `score` fallback, nor the workspace.
  Engine: the one-off migrations (v1 listings rename/copy, scrape-run rollups, config fill, the ad-hoc
  column list, stage 6/8/9 backfills in `hunts.create`, retired prompt rows) are deleted;
  `_refuse_unmigrated` stops a pre-v3 database with a message (v1 table not copied, `scrape_runs`, an
  unconfigured hunt, a hunt table without `stage`) so `listings_v1` is never dropped uncopied. Stage-11
  migration: drop `listings_v1`, `products` and `search_items.kind`; v1 `score` → `rating_overall`, and
  `score`/`components`/`component_values` added to each hunt's `hidden_columns` (§3: never dropped);
  v1 marketplace listings (no coordinates: v1 measured from the postcode on the fly) get their postcode
  centroid, else a re-judge rejected them as "distance unknown". Dead config: `home_postcode`,
  `mcp_secret` (and `users.sync`'s one-off adoptions: owner, MCP secret, Home, anchors), Criteria's
  `features`/`image_analysis` and `presets.FEATURE_QUESTIONS`; `presets.fill` is now just "a hunt
  inserted without a configuration gets its preset's" (the API always writes one). Tests: the v1-field
  fixture translator moved to `tests/conftest.py` (`split_v1`, `add_columns`), it returns v3 `Item`s;
  the `db` fixture sets the admin's Home (Zurich HB), which `home_postcode` used to seed; tests of the
  deleted migrations replaced by refusal + stage-11 tests. README rewritten for v3 (hunts, presets,
  screens, layout, alerts); `real-estate-spec.md` says which parts are current (§1, §9a). Verified on a
  copy of the real DB (backup `data/backups/dealcourier-pre-stage11-20261011.db`): 28,788 listings, all
  nine hunt tables' state/triage/notified/rank counts equal, 67 v1 scores carried over, 28,173 listings
  located; every hunt's cards, items, detail, map and pipeline answer; a 4-minute live run (Discord and
  mailbox off) queried every source of the enabled hunt cleanly; 3 flats and 3 goods re-judged with the
  real models. The real DB migrates on the next start; the app on :8000 still runs older code. 423 tests.
  `src` = 12,158 (−318, budget −500; v1.2 baseline 15,202 → −3,044, target ≈ 9,550 not reached):
  what is left over budget is mostly routers (`search_items`, `settings`, `mcp_server`) and the
  frontend, outside this stage's delete list.
