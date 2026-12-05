# Real estate: property hunts, location intelligence, maps, image analysis

Status: implemented in 1.2.0. Research date: 2026-10-05.

> **Update (2026-12-04):** Direct unblocked connectors (`immostreet`, `immobilier`) and the `realadvisor` `data-props` fix + detail enrichment are specified in [direct-property-connectors-spec.md](direct-property-connectors-spec.md).

> **Since v3** this is history except for §1 (source research, still the basis
> of `connectors/` and `geo/ch.py`) and §9a (alert emails, `connectors/mailbox.py`).
> Hunt "kinds" are gone: a flat hunt is the `flat` preset (`pipeline/presets.py`),
> criteria live in `pipeline/config.py`, the evaluation is the generic pipeline
> (`pipeline/`, markers and ratings instead of the property prompt), dedupe is in
> `intake.py`, and the Homes screen became the hunt workspace. See
> [v3-roadmap.md](v3-roadmap.md) for the current design.

DealCourier was built for second-hand goods: a hunt is a pool of AI-generated
**search terms**, each marketplace is queried term by term, and the evaluator
estimates a resale value. Flats and houses work differently. They are found by
**place + criteria** (offer type, rooms, rent, area), and whether one is worth it
depends mostly on **where** it is and **what it looks like**. Neither is in the
text the goods evaluator reads.

This spec adds property hunts as a second kind of hunt. They reuse the
scheduler, evaluation queue, AI client, triage and alerts, and replace
the term machinery with a criteria-driven search, a location report, local
market comparables and a vision pass over the photos.

---

## 1. Source research

Every portal was probed on 2026-10-05 with plain HTTP requests from a
residential connection.

| Source | Access | What it exposes | Verdict |
|---|---|---|---|
| **flatfox.ch** | Public JSON API `/api/v1/pin/` (bbox search, filters for offer type, category, price, min rooms; max 400 pins) and `/api/v1/public-listing/?pk=…&expand=images` (batched detail) | Exact lat/lon, net/gross rent and charges, rooms, living area, floor, year built/renovated, features (`balconygarden`, `view`, `lift`, ...), furnished/temporary flags, move-in date, full-size image gallery. Many listings carry an `smg_id`, so Homegate/ImmoScout24 inventory appears here too | **Tier 1**, implemented |
| **realadvisor.ch** | Server-rendered HTML with `<div data-props="...">` listing JSON (previously `self.__next_f` until Nov 2026), 24 listings per page, newest first, slugs `kanton-zug`, `stadt-winterthur`, `8304-wallisellen`; categories `wohnung`, `haus`, `wg-zimmer`; `mieten` and `kaufen`. Detail pages expose `original_id` (`smg_id`), `description`, and full `images` | Aggregator (SMG portals, flatfox, newhome, immobilier.ch, icasa, agencies). Lat/lng, gross rent, CHF/m²/year, rooms, bathrooms, living area, construction year, agency, full image list (public GCS bucket `aggregator-images`). Canonical detail URLs are joined from rendered card anchors (`listingSlug` on clickouts) | **Tier 1**, implemented (updated 2026-12-04) |
| **tutti.ch** (category `realEstate`) | Existing `__NEXT_DATA__` scraper, keyword search | Title, free text, PLZ + place, price as `1'890.- pro Monat`, one thumbnail plus a `big` rendition. No structured rooms/area/coords: these are regex-extracted and geocoded. Strong for private sublets and WG rooms that never reach the portals | **Tier 2**, implemented |
| anibis.ch | Same backend as tutti, but keyword search is ignored server-side (see `scrapers/anibis.py`) | Unfiltered latest listings only | Not used for property hunts |
| **immostreet.ch** | Server-rendered HTML (`<article class="results-item">`), 20/page, newest first (`?sort=dd`), `/in-{slug}` / `/in-{plz}` + `/preis--{max}` | SMG satellite portal (`homegate.ch` & `immoscout24.ch` links + `smg_id`), exact `lat`/`lng`, full gallery (`media2.homegate.ch`), description snippet, rooms, m², floor, available-from, agency | **Tier 1**, implemented (2026-12-04, see [direct-property-connectors-spec.md](direct-property-connectors-spec.md)) |
| **immobilier.ch** | Server-rendered HTML (`#filter-item-*`, 24/page, `?o=DateSortDesc&px={max}`), `/de/{offer}/{cat}/schweiz/{city}/seite-{n}` + `/api/objects/{id}/description` JSON | Agency-heavy CH portal (Livit, Wohnplus, etc.). Exact `data-latlng`, full photo gallery, net rent + Nebenkosten, rooms, m², full descriptions | **Tier 1**, implemented (2026-12-04, see [direct-property-connectors-spec.md](direct-property-connectors-spec.md)) |
| alle-immobilien.ch | HTML, ~20 per page | Homegate mirror (same SMG feed as `immostreet.ch`) | Redundant with ImmoStreet & RealAdvisor, not implemented |
| homegate.ch, immoscout24.ch, comparis.ch | **DataDome** challenge (`captcha-delivery.com`) on pages *and* `api.homegate.ch` | n/a | **Blocked. Deliberately not circumvented.** Covered indirectly via RealAdvisor and Flatfox `smg_id` listings |
| newhome.ch | Cloudflare managed challenge (intermittent) | n/a | Blocked, not circumvented |
| students.ch, wgzimmer.ch | 403 / reCAPTCHA on the search form | n/a | Blocked, not circumvented |

**Rule:** sources that put a bot challenge in front of their content are
treated as unavailable. No TLS impersonation, headless-browser evasion or
captcha solving. If one of them later offers an API or feed, it slots in as a
new `PropertySource`.

### Location intelligence services (all free, keyless)

| Service | Used for | Verified |
|---|---|---|
| `api3.geo.admin.ch/rest/services/api/SearchServer` | Geocoding addresses and places (tutti listings, UI place search) | ✓ returns lat/lon and a link to the building record |
| `api3.geo.admin.ch/.../MapServer/identify`, layer `ch.are.gueteklassen_oev` | Public transport quality class A–D at the address | ✓ |
| `api3.geo.admin.ch/.../ch.bfs.gebaeude_wohnungs_register/<id>` | Federal building register (GWR): construction year, storeys, dwellings, heating | ✓ |
| `wms.geo.admin.ch` GetFeatureInfo, layers `ch.bafu.laerm-strassenlaerm_tag` / `_nacht`, `ch.bafu.laerm-bahnlaerm_tag` | Modelled road and rail noise in dB(A) at the point. Not queryable via `identify` (raster), only via WMS | ✓ (test address: 66.7 dB road) |
| `transport.opendata.ch/v1/locations` + `/v1/connections` | Nearest stops; door-to-door commute to the hunt's anchors (walk to nearest stop + scheduled connection on a weekday 08:00) | ✓ (coordinate `from=` returns nothing, hence the stop step) |
| Overpass API (OSM) | Supermarkets, parks, schools, nightlife within walking distance | ⚠ frequently 504 / overloaded. Best-effort with mirrors and cache, never blocks an evaluation |
| Federal WMS (`wms.geo.admin.ch`) | Map overlays in the UI (noise, ÖV quality) | ✓ |

---

## 2. Concepts

### 2.1 Hunt kinds

`SearchItem.kind` is `"goods"` (default, all existing hunts) or `"property"`.
A property hunt ignores term pools, term scoring and `min_profit`, and stores
its search definition in `SearchItem.property_criteria` (JSON):

```jsonc
{
  "offer_type": "rent",                 // rent | buy
  "categories": ["apartment"],          // apartment | house | room
  "areas": [                            // where to search: centre + radius
    {"label": "Zürich", "lat": 47.3769, "lon": 8.5417, "radius_km": 6,
     "realadvisor_slug": null}          // optional override, else derived
  ],
  "rooms_min": 2.5, "rooms_max": 4,
  "price_min": null, "price_max": 2800,  // monthly gross rent, or purchase price
  "area_min": 55, "area_max": null,      // living area m²
  "features": ["balcony", "lift"],       // must-haves, see below
  "exclude_temporary": true,             // drop sublets / temporary
  "exclude_furnished": false,
  "anchors": [                           // places that matter to the user
    {"label": "ETH Zentrum", "lat": 47.3763, "lon": 8.5477,
     "max_minutes": 30, "weight": 1.0}
  ],
  "max_road_noise_db": 60,               // optional hard limits from the
  "min_oev_class": "B",                  // location report
  "image_analysis": true,
  "min_score": 65                        // overall 0–100 bar (AI + data)
}
```

Must-have features are **not** a hard prefilter. Advertisers tick attribute
boxes unreliably, and a balcony mentioned only in the text or visible only in
the photos is still a balcony, so each must-have becomes a filter question the
evaluator answers with the attributes, the text and the photo analysis as
evidence.

`SearchItem.platforms` lists the property sources (`flatfox`, `realadvisor`,
`tutti`). `min_value_factor`, `eval_hint`, `knowledge_base` and `custom_filters`
keep their meaning.

### 2.2 Listings

Property listings are ordinary `Listing` rows with these extra nullable columns:

| Column | Meaning |
|---|---|
| `latitude`, `longitude` | Exact if the source has them, else geocoded (address → place → PLZ centroid). `geo_precision` records which |
| `geo_precision` | `exact` / `address` / `place` / `postcode` |
| `rooms`, `living_area_m2` | Swiss room count (2.5 etc.) and m². Extracted from text for tutti |
| `image_urls` | Full gallery (JSON list), first entry mirrors `image_url` |
| `property_details` | JSON: offer type, category, rent net/charges, floor, year built, features, available from, address, agency, flags |
| `geo_report` | JSON location report (§3) |
| `market` | JSON local comparables (§4) |
| `image_analysis` | JSON vision result (§5) |
| `score` | 0–100 overall attractiveness from the property evaluator |
| `duplicate_of_id` | Set when the same flat was already stored from another source (§6). Duplicates are never evaluated or alerted |
| `image_hash` | 64-bit dHash of the cover photo, for cross-source dedupe |

Goods listings leave all of these NULL. `price` is monthly gross rent for rent
listings and the purchase price for buy listings.

---

## 3. Location report

Built per listing after the hard prefilter passes, so rejected listings cost no
lookups. Every lookup is cached in `geo_cache` keyed by service + coordinates
rounded to ~50 m (anchors and stops: ~100 m) so neighbouring listings and
re-evaluations are free. A failed lookup records `null` for that field and the
report notes it. Missing data is shown as unknown, never guessed.

```jsonc
{
  "oev_class": "A",                       // ÖV-Güteklasse, A best .. D, null = outside
  "road_noise_db": 58.2, "road_noise_night_db": 49.1, "rail_noise_db": 31.0,
  "nearest_stops": [{"name": "Zürich, Chaletweg", "distance_m": 61}],
  "commutes": [{"label": "ETH Zentrum", "minutes": 21, "transfers": 1,
                "walk_minutes": 2, "max_minutes": 30, "ok": true}],
  "building": {"year_built": 1930, "storeys": 6, "dwellings": 7,
               "heating": "heat pump"},
  "amenities": {"supermarkets_600m": 3, "parks_800m": 2, "schools_800m": 1},
  "distance_home_km": 4.1
}
```

Commutes: walk to the nearest stop at 80 m/min plus the first scheduled
connection departing after 07:45 on the next weekday. When the transit API is
unavailable, a crow-flies estimate (`straight km × 3.2 min + 8`) is stored and
marked `"estimated": true`.

Hard limits from the criteria (`max_road_noise_db`, `min_oev_class`, every
anchor's `max_minutes`) are applied after the report and before any AI call.
Unknown values do not fail a limit, because noise and ÖV data have gaps
outside built-up areas.

---

## 4. Local market comparables

The fair-rent estimate is anchored in data, not in the model's memory:

- Comparables are stored listings with the same offer type and category,
  coordinates within 1.5 km (widened to 3 km, then 6 km until ≥ 8 comps),
  known price and living area ≥ 15 m², a plausible CHF/m² (rent 8–150 per
  month, purchase 1,500–60,000), seen within the last 180 days, not
  duplicates. The bounds keep parking spaces and data-entry errors out of the
  median.
- Room-count bucket ±1 when possible.
- Reported: median and IQR of CHF/m² (monthly for rent, total for buy), comp
  count, radius used, and `expected_price = median CHF/m² × living_area`.
- RealAdvisor's own `gross_rent_m2yearly` is kept in `property_details` as a
  second opinion.

The evaluator receives these numbers and may adjust for condition, floor, view,
noise and features, but has to justify any deviation of more than 15%. With
fewer than 3 comps the market block says so and confidence is capped at 0.6.

`value_factor = estimated_value / price` keeps its goods meaning: above 1 is
cheaper than fair.

---

## 5. Image pipeline

Text undersells or oversells flats. Photos show renovation state, light,
kitchen and bathroom quality, and red flags.

1. **Collect**: sources store the full gallery in `image_urls` (Flatfox
   `images[].url`, RealAdvisor GCS URLs, tutti `big` rendition).
2. **Fetch**: up to `image_analysis_max_images` (default 6). Order: cover
   photo, then evenly spaced through the gallery so floor plans at the end are
   not the only interior shots. Downloaded with a 15 s timeout and a 10 MB cap,
   decoded with Pillow, converted to RGB, downscaled to ≤ 1024 px on the long
   edge, re-encoded as JPEG q=80. Nothing is written to disk.
3. **Fingerprint**: dHash of the cover photo goes to `image_hash` (dedupe, §6).
4. **Analyse**: one vision call per listing with all images, via the
   OpenAI-compatible content-array format (`image_url` with `data:` URLs).
   Model: `vision_model` in config; empty means image analysis is off globally.
   Prompt `property_image_analysis` (editable in the Prompts tab) returns:

```jsonc
{
  "rooms_seen": ["living", "kitchen", "bathroom", "bedroom", "floorplan", "exterior"],
  "condition": 4,                 // 1 derelict .. 5 new / fully renovated
  "renovation": "renovated ~5 years",
  "kitchen": 4, "bathroom": 3,    // 1..5, null if not shown
  "light": 4,                     // natural light 1..5
  "view": "open view over rooftops",
  "outdoor_space": "balcony, ~6 m²",
  "flooring": "parquet",
  "red_flags": ["visible damp stain in bathroom ceiling"],
  "staged_or_render": false,      // renders / stock photos make the rest unreliable
  "summary": "Bright renovated flat, modern kitchen, dated bathroom."
}
```

5. The result is stored in `image_analysis` and passed to the property
   evaluator as text. Vision failure never fails the evaluation: it proceeds
   text-only and notes that.

Cost control: vision runs only for listings that passed the hard prefilter
and the location limits, are not duplicates, and belong to a hunt with
`image_analysis: true`.

---

## 6. Cross-source dedupe

The same flat appears on Flatfox, RealAdvisor (which also aggregates
Flatfox) and sometimes tutti. When a new property listing is stored, an
earlier non-duplicate listing is its original if:

- it is from a different platform, seen within the last 60 days, **and**
- its coordinates are within 40 m (exact/address precision on both sides),
  rooms are equal (or one is unknown), and price is within 3%; **or**
- the cover-photo dHashes differ by ≤ 6 bits **and** the price is within 10%
  and the room count agrees (checked after the image fetch). The price check
  matters: agencies reuse one building photo or their logo as the cover of
  every flat they let in a block.

Only an older listing can be the original, so re-evaluating an original can
never turn it into a copy of its own duplicate.

A duplicate gets `duplicate_of_id`, is marked evaluated and filtered with
reason `duplicate of #id`, and is hidden from the Homes list unless asked for.
The original's detail view lists every source it was seen on.

---

## 7. Pipeline

```
scrape cycle
 ├─ goods hunts ───── term pools ─► per-marketplace workers (unchanged)
 └─ property hunts ─► per-source workers (one per source, shared across hunts)
        flatfox:      pins per area bbox (+ filters) ─► unseen pks ─► batched detail
        realadvisor:  page 1 per area slug + category (newest first)
        tutti:        "<category word> <place>" per area, category == realEstate
      ─► normalise to RawListing (+ geo/rooms/area/gallery/details)
      ─► store (geocode if needed, cross-source dedupe by geo+rooms+price)
      ─► eval queue
eval worker (property listing)
   1. prefilter: criteria (price, rooms, area, temporary/furnished, radius of
      any area, must-have features when known), duplicate check  → no cost
   2. location report (cached)                                 → free APIs
   3. location limits (noise, ÖV class, anchor commutes)        → free
   4. market comparables                                        → local DB
   5. images: fetch, dHash (dedupe again), vision analysis      → 1 vision call
   6. property_evaluation prompt                                → 1 text call
   7. pass = relevant ∧ score ≥ min_score ∧ value_factor ≥ min_value_factor
            ∧ all custom filters pass ─► alert
```

Sources honour their own delay (`flatfox_delay_seconds` 2 s,
`realadvisor_delay_seconds` 6 s, tutti's existing delay) and run in parallel
with each other and with goods marketplaces. Each source fetches each area
at most once per cycle no matter how many hunts include it.

### Property evaluation prompt

`property_evaluation` (seeded, editable) gets the structured facts, the
description (truncated to 4,000 chars), the location report, the market block,
the image analysis, the user's `eval_hint` / `knowledge_base` and the custom
filters. It returns:

```jsonc
{
  "is_relevant": true,              // is this the kind of home being hunted?
  "relevance_reason": "3.5-room flat for rent",
  "estimated_value": 2650,          // fair monthly gross rent / fair price, CHF
  "confidence": 0.7,
  "score": 78,                      // 0–100 overall attractiveness for THIS user
  "pros": ["21 min to ETH", "renovated kitchen"],
  "cons": ["66 dB road noise", "ground floor"],
  "extracted": {"rooms": 3.5, "living_area_m2": 72, "floor": 2,
                "available_from": "2026-12-01"},   // fills gaps for tutti
  "reasoning": "…",
  "filters": {"filter_1": {"passed": true, "reason": "…"}}
}
```

`components` stores pros, `component_values` stays empty, so the product
knowledge base is not polluted with flats.

---

## 8. UI

### Homes screen (new rail entry)

A triage view for property listings with a list/map toggle. Property listings
are removed from the Deals queue, whose filters (price ≤ 600 CHF, factor ≥ 1.4)
only make sense for goods.

- **List**: cover photo, rent, rooms, m², CHF/m², place, score pill, best
  commute, noise badge, source, age. Filters: hunt, source, verdict, price,
  rooms, area, max commute, max noise, min score, listed within -- number
  inputs rather than sliders, since rent bounds and commute minutes are
  numbers you already know. Persisted server-side like the deal filters. Sort:
  newest, score, value factor, price, CHF/m², commute.
- **Map**: Leaflet with OpenStreetMap (default) and Esri aerial base maps
  and OSM. Markers coloured by score (rose → peach → mint), sized by value
  factor, dashed and translucent when the location is only approximate; a
  canvas renderer instead of clustering, which keeps every listing visible at
  a few thousand points. Anchors drawn as labelled stars and search areas as
  dashed circles. Toggleable overlays from `wms.geo.admin.ch`: road noise (day
  and night), rail noise, ÖV-Güteklassen. A price layer colours every stored
  rent flat by CHF/m² between the 10th and 90th percentile, which shows
  expensive and cheap neighbourhoods at a glance -- dots rather than a heat
  map, because a heat map's intensity is density, not price. Clicking a marker
  selects the listing in the detail pane. No commute rings: crow-flies circles
  would contradict the routed commute times shown everywhere else.
- **Detail**: photo gallery with arrow-key paging; facts grid (rent net +
  charges, rooms, area, CHF/m², floor, year built from the listing or the GWR,
  available from); score, fair value, factor, confidence; pros/cons; location
  report (ÖV class, noise with a WHO 53 dB reference, commutes per anchor,
  nearest stops, amenities, building); market block (median CHF/m², IQR, n,
  radius) with a bar showing where this listing sits; image analysis; mini-map
  with dashed lines to the anchors; "also listed on"; shortlist / dismiss /
  re-evaluate with the same keys as Deals, plus ← → for photos.

### Hunt editor

"New hunt" asks Goods or Property. The property editor has offer type,
categories, sources, an area picker (search a place via geo.admin, then set
the radius; the circle is drawn on a small map, with click-to-move), rooms,
price and area ranges, must-have features, anchors (search a place, max
minutes), location limits, the image analysis toggle, min score / min factor,
evaluation hint and filter questions.

### Alerts

Property alerts read
`**2'450 CHF/mo** · 3.5 rooms · 78 m² · score 81 · ETH Zentrum 21 min · Kreis 6`
with the cover photo as thumbnail.

---

## 9. Configuration (config.yaml)

```yaml
vision_model: ""                   # e.g. "google/gemini-2.5-flash"; empty = no image analysis
image_analysis_max_images: 6
flatfox_delay_seconds: 2.0
realadvisor_delay_seconds: 6.0
geo_lookups_enabled: true          # location report master switch
overpass_url: "https://overpass-api.de/api/interpreter"
```

---

## 9a. Alert emails (Homegate, ImmoScout24, Comparis)

Added 2026-10-08. Homegate and Comparis stay unscraped (DataDome), but their
saved-search alert emails are read from a dedicated mailbox
(`realestate/mailalerts.py`), checked against real samples:

| | Homegate | Comparis |
|---|---|---|
| Listing id | ✅ in the link; equals Flatfox's `smg_id` | ✗ (link ids differ per email); identity = postcode + street + rooms + m² + title |
| Address, rent, rooms, m² | ✅ | ✅ (some cards lack m² or rooms) |
| Photo | one, full size by dropping the thumbnail transform | about a third of cards; the rest are a placeholder |
| Link | `homegate.ch/mieten/<id>` | redirect, works in a browser, 403 for scripts |
| Description, gallery, floor, features | ✗ | ✗ |
| Price changes | — | separate "updated prices" section |

- **Mailbox**: IMAP, read-only (`EXAMINE`, `BODY.PEEK`), polled every
  `mail_alert_poll_minutes` (5). A UID watermark in the settings table means
  nothing is imported twice; a changed UIDVALIDITY re-reads the last three
  days, which is safe because importing is idempotent. Credentials:
  `mail_alert_user`, `mail_alert_password` (a Gmail app password; write-only
  in the UI, also `MAIL_ALERT_PASSWORD`).
- **Routing**: each card goes to the first enabled home hunt that has the
  source switched on, matches the offer type, and whose areas contain the
  geocoded address. Cards outside every hunt are dropped.
- **Price updates** change the stored price, keep a `price_history`, and
  queue a re-evaluation; `notified` is kept so nothing is alerted twice.
- **Richer record wins**: a Homegate card is matched exactly to a Flatfox
  copy by id, and both sources are matched by location like any other. When
  an email copy and a scraped copy are the same flat, the email copy becomes
  the duplicate even if it arrived first.
- **Alert guarantees**: a hunt can declare what its alert filters already
  ensure (`alert_guarantees`: `balcony`, `not_ground_floor`). Email listings
  then get those as known facts, and the matching must-have question is not
  asked. The evaluator is told the email has no text, so missing information
  lowers confidence instead of failing the flat.
- **ImmoScout24** (added 2026-10-10) sends the same SMG template as Homegate,
  but its listing links are click-tracking redirects with no id. The id is
  taken from the card photo, whose URL carries it; ImmoScout24 and Homegate
  serve the same photo under the same id, confirming the shared id space. The
  pairing of photos to cards is only trusted when the counts match; otherwise
  the card gets an identity from its contents and no `smg_id`, rather than
  risking its neighbour's id. One flat reported by Homegate, ImmoScout24 and
  Flatfox is judged once, with the Flatfox copy preferred.
- Non-homes in alerts (parking, storage, shops, take-aways) are classified
  `other` from the title and dropped by the category check.

## 10. Out of scope / follow-ups

- Homegate / ImmoScout24 / Comparis / Newhome direct access (bot-protected; covered indirectly via `immostreet.ch`, `realadvisor.ch`, `flatfox.ch`, and optional alert emails).
- Price-history tracking of a listing across re-posts.
- Isochrone polygons (would need a routing engine).
- MCP `create_hunt` for property hunts, and "Describe a hunt" drafting a home
  hunt. Existing MCP tools keep working and list hunts with their kind.
- Paging past RealAdvisor's first page: it ignores `?page=`, so a busy area
  has to be split into smaller areas to see more than 24 new listings per
  cycle.
