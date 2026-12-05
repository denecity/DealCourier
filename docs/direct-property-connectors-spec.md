# Direct Swiss Real-Estate Connectors — Eliminating Hard Reliance on Alert Emails

Status: approved & implemented (2026-12-04).

## 1. Problem & 2026-12-04 Live Portal Probe

Half of DealCourier's configured property sources (`homegate`, `immoscout24`, `comparis`) currently arrive only via the IMAP alert mailbox (`connectors/mailbox.py` + `realestate/mailalerts.py`). Alert emails have two structural limits:

1. **Operational dependency:** users must maintain saved searches on three external sites and configure a dedicated IMAP mailbox with app passwords.
2. **Thin data:** alert cards carry only title/facts, address, rent, rooms, area (sometimes missing), and at most one thumbnail—no description text (so `befristet`/sublets and features are hidden), no full photo gallery for `photo_markers`, and often click-tracking redirect links.

On **2026-12-04**, every major Swiss portal was re-probed over plain HTTP (honouring **Directive 7** in `docs/v3-roadmap.md`: no DataDome/Cloudflare/CAPTCHA evasion):

| Portal | 2026-12-04 Probe Result | Coverage & Data Exposed | Verdict |
|---|---|---|---|
| `homegate.ch` / `api.homegate.ch` | `403` (`x-datadome: protected`) | Blocked | **Stays unscraped** |
| `immoscout24.ch` | `403` (`x-datadome: protected`) | Blocked | **Stays unscraped** |
| `comparis.ch` | `200` on 1st request, `403` (`x-datadome: protected`) immediately after | Meta-aggregator only | **Stays unscraped** |
| `newhome.ch` | SPA shell `200`, `service.newhome.ch` search API `403` (Cloudflare challenge) | Cantonal-bank portal | **Stays unscraped** |
| **`immostreet.ch`** | **`200 OK`**, no DataDome/Cloudflare, `robots.txt` allows `/` | SMG satellite portal (`homegate.ch` & `immoscout24.ch` inventory). Exact `smg_id`, exact `lat`/`lng`, full gallery (`media2.homegate.ch`), description snippet, rooms, m², floor, available-from, agency | **Implement** (`connectors/immostreet.py`) |
| **`realadvisor.ch`** | **`200 OK`**, broken since **2026-11-17** (4,945 consecutive `format` errors) | Moved listing JSON from `self.__next_f` into `<div data-props="...">`. Aggregator for Homegate, ImmoScout24, Newhome, Immobilier.ch, iCasa & agencies. Detail pages expose `description`, full `images`, and `original_id` (`smg_id`) | **Fix & enhance** (`connectors/realadvisor.py`) |
| **`immobilier.ch`** | **`200 OK`**, `robots.txt` allows `/de/mieten/...`, `/de/kaufen/...` | Agency portal (Livit, Wohnplus, etc.; 252 Zürich rentals). Exact `data-latlng`, full photo carousel, net + Nebenkosten breakdown, `/api/objects/{id}/description` JSON | **Implement** (`connectors/immobilier.py`) |
| `flatfox.ch` | **`200 OK`** public JSON API | Primary portal + `smg_id` republisher. Existing `/api/v1/pin/` silently caps at 400 pins on dense bboxes | **Harden** with recursive bbox quadtree subdivision |
| `icasa.ch` / `ronorp.net` / `urbanhome.ch` | `200 OK`, unblocked | Smaller/niche volume (e.g. `icasa.ch` had 3 residential Zürich listings `<= 1,800 CHF`; `ronorp.net` is mostly WGs/sublets/commercial) | **Deferred follow-ups** if tail gaps remain |

---

## 2. Connector Designs

### 2.1 `connectors/immostreet.py` (`ImmoStreet`)

SMG's satellite site (`immostreet.ch`; `alle-immobilien.ch` and `home.ch` expose the same SMG backend).

- **Contract:** `name = "immostreet"`, `country = "CH"`, `currency = "CHF"`, `query_types = {"area"}`, `min_gap = 4.0`, `max_per_hour = 90`.
- **URL pattern & pushdown:**
  `https://www.immostreet.ch/de/{offer}/{cat_path}/in-{slug}` + (`/preis--{int(price_max * 1.1)}` when `price_max` is set) + `?sort=dd` (`&pageNum={page}` for page > 1), where `offer ∈ {"rent": "mieten", "buy": "kaufen"}` and `cat_path ∈ {"apartment": "wohnung", "house": "haus"}`.
- **Slug / PLZ resolution & Switzerland-fallback guard:**
  - `slug_candidates(area)` looks up `nearest_postcode(lat, lon, "CH")` and yields `[slugify_de(place.split("(")[0]), plz]` (using German transliteration `ä->ae, ö->oe, ü->ue, ß->ss`, falling back to `area["label"]`).
  - Process-lifetime cache `_slugs` keyed by `(round(lat, 3), round(lon, 3))`.
  - Unknown slugs on ImmoStreet return `200` with `<h1>Wohnung mieten: Switzerland</h1>` (unfiltered whole-Switzerland results) instead of `404`. `_resolve_slug` detects that `<h1>` fallback and retries the postcode candidate (`in-8050`) before giving up.
- **Pagination & circle filtering:**
  Up to `MAX_PAGES = 2` (20 cards/page), stopping after page 1 unless page 1 had `PAGE_SIZE = 20` articles AND at least one unseen `source_id`. Filters sightings by `source_id not in known` and `haversine_km <= area["radius_km"]`.
- **Empty results vs format error:**
  `0` `<article class="results-item">` elements returns `[]` only if empty-result text (`keine Objekte mit Ihren Suchkriterien` / `no-results`) is present; otherwise records `error="format"`.
- **Field extraction & dedupe:**
  - `source_id`: `data-ad-id` (SMG listing id).
  - `url`: direct `https://www.homegate.ch/...` or `https://www.immoscout24.ch/...` link (`via` = `"homegate"` or `"immoscout24"`).
  - `smg_id`: `source_id` when numeric — matches Flatfox's `smg_id` and Homegate/ImmoScout24 email alerts in `intake.same_listing()`. Because ImmoStreet sightings do not set `from_email=True`, `intake.link()` automatically prefers the richer ImmoStreet listing over thin alert-email copies.
  - `images`: carousel `<div class="slide"><img src="...">` URLs stripped of trailing `/tn/\d+/\d+` (verified `200 OK` full-size JPEG), keeping the thumbnail URL in `attributes["thumbnail"]`.
  - `price`, `lat`/`lon` (`data-map-location`), `geo_precision` (`"exact"` when `data-map-address="true"` and street != `"Adresse auf Anfrage"`, else `"address"`), `rooms`, `living_area_m2`, `floor`, `available_from`, `object_type`, `agency`, `text` (description snippet), and `is_temporary` / `is_furnished` flags.

### 2.2 `connectors/realadvisor.py` (`RealAdvisor` fix & detail enrichment)

RealAdvisor migrated away from Next.js `self.__next_f` RSC streams to HTML `data-props` attributes (`<div data-props="{&quot;listings&quot;:[...]}">`).

- **Dual-format parser (with legacy compatibility):**
  1. `props_listings(page)` scans `data-props="..."` attributes for `"listings"` JSON arrays.
  2. `extract_cards(page, offer_path, cat_path)` captures rendered card anchors in order, handling both direct detail paths (`/de/mieten/.../<slug>-XXXX-XXXX`) and clickout links (`/de/listing-clickout?id=...&listingSlug=<slug>` -> canonical `https://realadvisor.ch/de/{offer}/{cat}/{slug}`), extracting the card cover storage URL (`aggregator-images/...`) and bullet points.
  3. Pairs `listings[i]` with `cards[i]` when counts align (falling back to title prefix matching), and builds `address` from `route + street_number` + `postcode + locality` when `record["address"]` is omitted.
  4. Falls back to the legacy `rsc_blob` / `extract_listings` / `card_urls` parser if `data-props` is absent.
- **Bounded detail-page enrichment (`MAX_DETAIL = 5`):**
  For unseen listings within the search radius and price bound that have a canonical detail URL and lack `text`, `_fetch` fetches the detail page (`quiet=True`, never letting a single 404 detail page poison the batch error unless `blocked`) and extracts full `description`, `bullet_points`, `address`, full `images` gallery, `rent_net_monthly`, `rent_extra`, `living_surface`, `gross_rent_m2yearly`, and `smg_id` (when `portal in ("homegate", "immoscout24")` and `original_id` is numeric).

### 2.3 `connectors/immobilier.py` (`Immobilier`)

Swiss agency-heavy portal (`immobilier.ch`) with open HTML search pages and a public JSON description API.

- **Contract:** `name = "immobilier"`, `country = "CH"`, `currency = "CHF"`, `query_types = {"area"}`, `min_gap = 4.0`, `max_per_hour = 90`.
- **URL pattern & pushdown:**
  `https://www.immobilier.ch/de/{offer}/{cat_path}/schweiz/{city_slug}/seite-{page}?o=DateSortDesc` + (`&px={int(price_max * 1.1)}` when `price_max` is set).
  - Using `/schweiz/{city_slug}/` avoids needing a canton slug. `city_slug` normalizes `nearest_postcode()` place names by stripping `(Kreis ...)` and trailing canton suffixes (`\s+[A-Z]{2}$`), ASCII-transliterating umlauts, and applying `CITY_ALIASES` (`geneve -> genf`, `fribourg -> freiburg`, `neuchatel -> neuenburg`, `sion -> sitten`).
- **Card parsing & enrichment:**
  - Parses `<div id="filter-item-<id>"` blocks (24/page, up to `MAX_PAGES = 2`).
  - `data-count="0"` empty pages return `[]` cleanly; 0 cards without `data-count="0"` reports `error="format"`.
  - Extracts `data-latlng` (`exact` if street present, else `address`), `/Medias/.../NewThumbnail/...` -> `/full/` gallery, net + Nebenkosten gross rent (`CHF 3'690.-/Monat (+440.- Kosten)` -> `rent_net=3690`, `rent_charges=440`, `price=4130`), rooms, `living_area_m2`, agency, and postcode (via `nearest_postcode(lat, lon, "CH")` when omitted in card text).
  - Bounded description enrichment (`MAX_DETAIL = 6`): fetches `GET /api/objects/{id}/description` (`quiet=True`) for unseen listings inside the radius to populate `title`, `text`, `is_temporary`, and `is_furnished`.

### 2.4 `connectors/flatfox.py` (quadtree bbox subdivision)

When an area's `/api/v1/pin/` query hits `PIN_LIMIT = 400`, Flatfox silently truncates pins and marks `present = None`. `subdivide(box)` splits any saturated bounding box into 4 quadrants recursively up to `MAX_SUBDIVIDE_DEPTH = 2` (up to 16 tiles, deduplicated by `pk`), preserving complete coverage even for hunts without a tight `price_max`.

---

## 3. Configuration, Presets & UI

- **Connector registry (`connectors/__init__.py`):** registers `ImmoStreet` and `Immobilier`.
- **Platform lists (`settings.py`):** adds `"immostreet"` and `"immobilier"` to `PROPERTY_PLATFORMS` and `ALL_PLATFORMS` (automatically defaulting enabled for existing installs via `KNOWN_SHOPS_KEY`).
- **Default flat preset (`pipeline/presets.py`):** `["flatfox", "immostreet", "realadvisor", "immobilier", "tutti"]`.
- **Identity tokens (`web/frontend/static/css/themes.css` & `js/charts.js`):** `--emerald` for `immostreet`, `--salmon` for `immobilier` in both dark and light themes.

---

## 4. Rollout & Mail-Service Retirement Protocol

1. Deploy the new connectors alongside existing `mailbox` (`comparis`, `homegate`, `immoscout24`) on Hunt 9 (`Flat: Stadt Zürich`) for a **5–7 day bake-off**.
2. Inspect unique mail-only listings captured during the bake-off window:
   ```sql
   SELECT l.source, count(*)
   FROM listings l
   LEFT JOIN listings d ON l.entity_id = d.id
   WHERE l.source IN ('homegate', 'immoscout24', 'comparis')
     AND l.first_seen >= datetime('now', '-7 days')
     AND (l.entity_id IS NULL OR l.entity_id = l.id OR d.source IN ('homegate', 'immoscout24', 'comparis'))
   GROUP BY l.source;
   ```
3. Once overlap confirms direct connectors cover SMG/Comparis satisfactorily (or once only a negligible tail remains), turn off `comparis`/`homegate`/`immoscout24` in the hunt and clear `mail_alert_user`/`mail_alert_password` to stop IMAP polling completely.
