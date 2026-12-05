# DealCourier

Runs **hunts** for you: it keeps asking second-hand marketplaces (**tutti.ch**, **ricardo.ch**, **anibis.ch**, **eBay**, **kleinanzeigen.de**) and property sources (**flatfox.ch**, **immostreet.ch**, **realadvisor.ch**, **immobilier.ch**, optional portal alert emails) for what you are after, has an AI model answer your questions about each listing and rate it, ranks it, and pings your phone the moment something good appears — so you can be the first to react.

A hunt starts from a preset — **flat or house**, **second-hand item**, **job** — or from a sentence ("Describe a hunt"), and is then just its configuration: how listings are asked for, which steps judge them, its metrics (figures, questions and ratings, any of which can gate), and how many passes a day you want. A flat is judged on where it is (commutes, noise, public transport, building), its price per m² against its neighbours and what its photos show; an item on its fair value against the asking price. See [Hunts](#hunts).

The interface is a self-hosted web app (installable on a phone), for you and a few people you allow to sign in with Google. You run it on your own machine and open it in a browser.

```
2024 Denis Titov  ·  dtitov@ethz.ch
```

---

## Table of contents
1. [How it works](#how-it-works)
2. [Prerequisites](#prerequisites)
3. [Initial startup (for users)](#initial-startup-for-users)
4. [Configuration reference](#configuration-reference)
5. [Hunts](#hunts)
6. [Finding a home](#finding-a-home)
7. [The screens](#the-screens)
8. [Project layout](#project-layout)
9. [Notifications](#notifications)
10. [Troubleshooting](#troubleshooting)

---

## How it works

1. You create a **hunt** from a preset or a one-line description (e.g. "a 3.5-room flat near ETH under 2,800" or "mechanical sewing machines to flip").
2. Its **generators** say how listings are asked for: a pool of AI-generated **search terms** (brand names, misspellings, German/English), each scored on how many *relevant* listings it turns up, or **areas** (a place and a radius) for property sources and alert emails.
3. Every source runs continuously in its own thread and takes turns between the hunts using it. Listings are stored once, shared by every hunt that wants them, and the same thing seen on two sources is linked.
4. Each new listing runs through the hunt's **pipeline**, cheapest step first: rules (price, distance, size, area…), location (distance, travel times, a location report), market comparables, then the AI — one cheap call that answers your questions from the text, optionally a vision call for the photos, and a judge that rates the listing on your criteria and estimates its fair value without seeing the asking price.
5. The **rank** is the weighted mean of those ratings. A listing **passes** when it clears the hunt's gates and its rank reaches the threshold — fixed, or calibrated so you get about the number of passes per day you asked for.
6. Passes are pushed to your phone right away (web push, no extra app), and go to the hunt's Inbox, where you shortlist, dismiss or move them along a board.

Everything runs locally. The only things that leave your machine are the listing text sent to your AI provider for valuation, and the alerts, which go encrypted through your browser's push service (Apple, Google, Mozilla or Microsoft) to your devices.

---

## Prerequisites

- **Python 3.11 or newer.** Check with `python --version` (Windows) / `python3 --version` (macOS).
- An **AI API key** from any OpenAI-compatible provider. DealCourier does not care which vendor — see [Configuration reference](#configuration-reference). The defaults assume [OpenRouter](https://openrouter.ai) because one key gives you access to hundreds of models (including free ones).
- *(Optional)* a phone for alerts. They need the dashboard on a public HTTPS address (see `scripts/tunnel.ps1`); on an iPhone, iOS 16.4 or newer.

> Recommended (not required): [`uv`](https://docs.astral.sh/uv/) — a fast Python package manager that creates the virtualenv and installs dependencies for you. The startup scripts use it if present, otherwise they fall back to plain `pip`.

---

## Initial startup (for users)

These steps assume you cloned the repo and are in the project folder.

### 1. Create your config file
A clean template is shipped as **`config_init.yaml`**. Copy it to `config.yaml` and edit it:

```bash
# Windows (PowerShell / cmd)
copy config_init.yaml config.yaml

# macOS / Linux
cp config_init.yaml config.yaml
```

Open `config.yaml` in a text editor and set **at minimum**:

```yaml
api_key: "sk-or-...your key..."     # your AI provider key
base_url: "https://openrouter.ai/api/v1"
default_model: "deepseek-v4-flash"
terms_model: "z-ai/glm-5.2"
```

`config.yaml` is in `.gitignore`, so your key is never committed. You can also put the key in a `.env` file instead (see below).

### 2. (Optional) Use a `.env` file for secrets
Copy `.env.example` to `.env` and fill it in. Environment variables override `config.yaml`:

```env
API_KEY=sk-or-...
BASE_URL=https://openrouter.ai/api/v1
```

### 3. Install dependencies & run

The easiest way is to use the bundled launcher scripts (see next section), which handle the virtual environment for you. Or run manually:

```bash
# with uv (recommended)
uv sync
uv run dealcourier
#  ── or ──
uv run python -m dealcourier.main

# with plain pip
python -m venv .venv
# Windows:  .venv\Scripts\activate
# macOS:    source .venv/bin/activate
pip install -e .
python -m dealcourier.main
```

### 4. Open the dashboard
On startup DealCourier prints the dashboard URL, e.g.:

```
Web dashboard: http://192.168.1.42:8000
```

Open it in your browser (locally `http://127.0.0.1:8000`). The database and log directories are created automatically on first run, and the default AI prompt templates are seeded.

> **First run note:** each source starts querying within a few seconds of startup, as soon as some enabled hunt uses it.

### One-click launchers
- **Windows:** double-click **`start.bat`** (or run it from a terminal).
- **macOS:** double-click **`start.command`** (or run `./start.command` in Terminal). The first time, macOS may gateblock it — right-click → *Open* → *Open* to allow it.

Both scripts: create/activate `.venv` if missing, install the project into it, then launch DealCourier and keep the window open so you can see logs and stop it with `Ctrl+C`.

---

## Configuration reference

All settings live in `config.yaml` (template: `config_init.yaml`). Environment variables override the file.

### AI backend (OpenAI-compatible)
DealCourier sends requests to any endpoint that speaks the OpenAI **Chat Completions** API. Just point it at your provider:

| Key | Meaning | Example |
|---|---|---|
| `api_key` | Your provider API key | `sk-or-...` |
| `base_url` | Provider's OpenAI-compatible base URL | `https://openrouter.ai/api/v1` |
| `default_model` | Model id for the high-volume listing-evaluation pass | `deepseek-v4-flash` |
| `terms_model` | Model id for the low-frequency search-term generation. Empty = reuse `default_model` | `z-ai/glm-5.2` |
| `search_item_model` | Model id for **Describe a hunt**. Runs once per new hunt and writes a whole configuration plus a long knowledge base, so this is the one worth spending on. Empty = reuse `terms_model` | `anthropic/claude-opus-5` |
| `vision_model` | Vision-capable model for photo markers. Empty = no photo analysis | `google/gemini-2.5-flash` |
| `ai_max_tokens` | Max tokens per AI response | `4096` |
| `ai_request_timeout_seconds` | HTTP timeout for AI calls | `60` |

**Common `base_url` values:**

| Provider | `base_url` | Model id style |
|---|---|---|
| OpenRouter | `https://openrouter.ai/api/v1` | `vendor/model`, e.g. `z-ai/glm-5.2`, `deepseek/deepseek-chat` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini`, `gpt-4.1` |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat`, `deepseek-reasoner` |
| Groq | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` |
| Together | `https://api.together.xyz/v1` | `meta-llama/...` |
| Ollama (local) | `http://localhost:11434/v1` | `llama3.2` |

**How the key is read** (`src/dealcourier/config.py`): on startup `load_config()` reads `config.yaml` with PyYAML, maps each key onto the `Config` dataclass, resolves `${VAR}` references from the environment, then applies environment overrides (`API_KEY`, `BASE_URL`, `DEALCOURIER_HOST/PORT/DB`). `python-dotenv` loads `.env` first. The single provider client (`src/dealcourier/ai/providers/openai_compatible_provider.py`) is built once from `api_key` + `base_url` and reused for every call; only the `model` field changes between judging (`default_model`, or the hunt's own model), term generation (`terms_model`), hunt drafting (`search_item_model`) and photos (`vision_model`, or the hunt's own).

**Cost tip:** because all calls go to one OpenAI-compatible backend, you can pick any cheap model for the bulk eval pass and a smarter one for term generation — both billed by the same provider. Search terms are generated once per hunt (cheap), while every listing that survives the rules costs one or two calls (the cost driver), so keep `default_model` cheap. A hunt can name its own model and vision model in its settings.

### Would an OpenRouter key work "exactly as well"?
Yes — and that's now the default. OpenRouter speaks the OpenAI Chat Completions API, so DealCourier treats it like any other OpenAI-compatible backend. The only thing to watch is the **model id format**: OpenRouter expects `vendor/model` (e.g. `z-ai/glm-5.2`, `deepseek/deepseek-chat`), whereas a direct OpenAI/DeepSeek key uses bare model names. Set `base_url` and the model ids to match your provider and it just works.

### Location
Every listing's distance is measured from your Home, set under **Settings → Location** as a postcode or an address (per user; without one, the admin's is used). Other places that matter (work, university) are added under **Settings → Places** and used by hunts for travel times. Locations go through the geo layer (`src/dealcourier/geo/`): a provider per country (Switzerland: geo.admin, transport.opendata.ch, noise, transit class, building register, noise and transit map overlays) and a global one for everywhere else (GeoNames postcodes, Photon geocoding, OSRM travel times, OpenStreetMap and Esri aerial maps). Swiss and Liechtenstein postcodes are bundled in `src/dealcourier/data/postcodes/`; another country's table is downloaded once, the first time a listing there needs it. An unknown postcode yields **no** distance rather than a guessed one — it shows as `-`.

Refresh the bundled tables with `uv run python scripts/update_postcodes.py`.

### UI
`theme` — `dark` (default) or `light`, picked under **Settings → Appearance** and written back to `config.yaml`.

### Server
`host` (`0.0.0.0` = expose on LAN), `port` (default `8000`), `database_path`, `log_file`, `log_level`. Sign-in: `google_client_id`, `google_client_secret`, `allowed_emails` (not checked while sign-in is open: any Google account with a verified address gets in, with full access to every hunt and setting; `users.OPEN_SIGN_IN` and `users.SHARED` switch this back), `allow_local_without_login`. The MCP endpoint for Claude lives at `/mcp/<token>`, one token per user, issued from **Settings → Access**; `mcp_allowed_hosts` lists the public host names it answers to.

### Scheduler
There is no scrape interval. Each source (tutti, ricardo, anibis, eBay, Kleinanzeigen, flatfox, ImmoStreet, RealAdvisor, immobilier.ch, the alert mailbox) has its own thread that takes turns between the hunts using it (the hunt served least goes next) and paces itself:

- never faster than the source's floor (ricardo 30 s, Kleinanzeigen 15 s, RealAdvisor 6 s, eBay 5 s, ImmoStreet 4 s, immobilier.ch 4 s, the mailbox 60 s, the rest 2 s) or twice its measured response time, and never slower than every 5 minutes;
- faster after finding something new (gap ×0.7), slower after finding nothing (×1.25), slower still after errors (×2, ×4 when blocked); three blocked answers in a row trip a breaker that re-probes hourly;
- scaled by the hours of day when that source usually turns up new listings, with a hard cap of queries per hour.

The **Activity** screen shows every source's state, gap and last action, the action log, and has **Pause / Resume** (persisted across restarts), **Run now** (all sources, or one) and per-source **Turn off** (the same as the shop toggles). The action log is kept in full for 30 days, then as daily totals per source and hunt.

`eval_workers` (default `2`) is the number of pipeline workers judging listings while the sources keep querying. Raise it only if your provider's rate limit allows more concurrent requests; each worker is one in-flight AI call. Cheap steps of every queued listing run before any AI step.

**Ricardo auctions.** Whether auctions and free listings are kept is set **per hunt** (*Include auctions* / *Include free*), not globally. `ricardo_auction_max_hours` (default `72`) skips auctions ending further out than that: a lot closing in three weeks is not actionable now, and its price is a current bid that will have moved. `0` keeps them all. Listings that are *both* an auction and a Sofortkauf count as buyable, so they survive even with auctions turned off. Note that an auction's recorded price is its *current bid*, so a long-running auction's value factor is optimistic and will decay as bids come in. The same bound applies to eBay auctions.

**eBay** is read through its official Browse API, never its pages (eBay forbids scraping). Create a Production keyset at [developer.ebay.com](https://developer.ebay.com) and enter the App ID and Cert ID under Settings → Scraping (or `ebay_client_id` / `ebay_client_secret` in `config.yaml`, the secret also as `EBAY_CLIENT_SECRET`). When eBay asks about marketplace-account-deletion notifications, choose the exemption: DealCourier stores no eBay user data. `ebay_marketplace` (default `EBAY_CH`) sets the site whose prices and currency are shown; only items that ship to its country come back. eBay anonymises item postcodes, so eBay listings are placed by city when eBay gives one. Without keys eBay shows as *off*.

**Kleinanzeigen** (Germany) has no API; its search page is read the way robots.txt allows: page one of a plain keyword search, newest first, no radius or price filters. Listings arrive in EUR with a German postcode (GeoNames DE is downloaded on first use), so a hunt's distance limit works across the border. Wanted ads ("Suche …", "… gesucht") are dropped. Price limits are compared as plain numbers, so a hunt's CHF band applies to EUR prices as if 1:1.

### Which search terms actually work
A term that finds nothing still costs a query — 30 seconds on ricardo. So DealCourier scores each `(search item, marketplace, term)` combination and spends its queries on the ones that pay.

- **The reward is relevance, not volume.** A broad term committing 200 listings of the wrong product ranks *below* a precise one committing 20 of the right one. That's what the AI's `is_relevant` verdict is for; deal quality is deliberately excluded, since a bad price is a property of the market that day, not of the term.
- **Old evidence decays**, so a term that stopped working stops being picked, with a half-life of about seven queries.
- **Selection is Thompson sampling, not a ranking.** Each query draws from every term's estimated yield; a proven term wins most draws, an uncertain one still wins some.
- **Nothing gets permanently buried.** New terms are tried first, in turn, and because the evidence decays no term's score is ever certain — so a term that was dead last month can come back when the market shifts. A hunt's **Pipeline** tab shows the per-term numbers.

### Notifications
`vapid_private_key`, the key that signs every alert, generated on first use. Who gets alerts is set per device, not here. See [Notifications](#notifications).

### Testing
`uv sync --group dev` then `uv run pytest`. The suite covers the connectors (against recorded fixtures), intake, the scheduler's pacing, the pipeline and its components, calibration, the API and user scoping, the config writer and schema migrations — no network or API key needed.

---

## Hunts

**+ New hunt** on the start screen offers the presets; **Describe a hunt** drafts a whole hunt from a sentence (*"I want to flip mechanical sewing machines, mostly Bernina and Pfaff, up to 400 CHF, only working machines"*): its preset, sources, thresholds, places, questions, ratings, search-term guidance and a markdown knowledge base with brand tiers and typical Swiss used prices. It runs in the background (up to a minute) and the hunt appears when it is done; point `search_item_model` at the best model you have. The same tools are available to Claude through the MCP endpoint.

A hunt's **Settings** tab holds everything it runs on:

| Setting | What it does |
|---|---|
| **Sources** | Which sources this hunt uses (a source must also be on globally, under Settings → Marketplaces). |
| **Search terms** | For term hunts: guidance for specific and general terms and how many of each. Terms are generated once and scored as they are used. |
| **Where** | For place hunts: areas (place + radius), offer type, kind of home, places that matter with a travel-time limit each, what your alert emails already filter for. |
| **Metrics** | Everything worked out or asked about each listing, in one list ([docs/metrics-spec.md](docs/metrics-spec.md)). A **formula** is computed from the listing's fields (`price / living_area_m2`); a **question** is answered by the AI from the listing's data, the alert's guarantee, the text or the photos; a **score** is rated 0–100 by the judge and weighted into the rank. A listing missing an input shows —. Give a metric a **pass rule** (min/max, yes/no, allowed values) and it gates, as early as its inputs are known: a price or price-per-m² limit before any AI call, a question after the text is read, a value factor after the judge. **Pinned** metrics show as bullets under the price on each listing; every metric is a column you can show, sort and filter by. Price, rooms, area, noise, transit class, distance, profit, value factor, auctions and free listings are all metrics. |
| **Passing** | A fixed minimum rank, or a target number of passes per day: the threshold is then calibrated daily on the last 90 days of ranks. The Pipeline tab previews what a target would have given over the last week. |
| **Alert me** | Push this hunt's passes to your devices. Per person and off until you turn it on; see [Notifications](#notifications). |
| **Model, vision model** | This hunt's own models; empty uses the global ones. |
| **Evaluation hint, knowledge base** | Short per-listing guidance and long reference material for the model; the knowledge base is a stable prompt prefix, so providers with prefix caching serve it cheaply. |

Settings apply to listings judged from then on; **Re-judge all** on the Pipeline tab judges everything again under today's settings (earlier judgements are kept).

**Tips.** Set a price band and a distance: they are free and stop most listings before the model. Add a question that must be yes for the common false positive ("Is this a standalone GPU, not a laptop?"). Fill the knowledge base for niche categories. Start with tutti, which answers fastest; ricardo rate-limits hard.

---

## Finding a home

**New hunt → Flat or house.** A flat hunt has no search terms: it is one or more **areas** (a place and a radius), a few bounds (offer type, flat/house/WG room, rooms, price, living area), the **places that matter** to you (work, university — used for travel times), and how strict the judgement is. The research behind the sources and the Swiss location services is in [docs/real-estate-spec.md](docs/real-estate-spec.md) (§1, §9a); the rest of that document is the v1 design.

**Sources.** Flatfox (public JSON API, exact coordinates, full photo galleries), ImmoStreet (SMG satellite portal carrying Homegate and ImmoScout24 listings with `smg_id`, exact coordinates, galleries and descriptions), RealAdvisor (aggregator carrying Homegate, ImmoScout24, Newhome, immobilier.ch, iCasa and agency listings), immobilier.ch (Swiss agency portal with exact coordinates and galleries) and tutti's real-estate category (private sublets and WG rooms). Homegate, ImmoScout24, Comparis and Newhome put a bot challenge in front of their pages; DealCourier does not try to get around that, and gets their inventory through direct unblocked portals and aggregators instead. The same flat seen on two sources is linked and judged once.

**What each listing gets**, cheapest first, so a flat that is too expensive never costs a lookup and one on a motorway never costs a token:

1. Hard bounds from the hunt (price, rooms, area, area radius, temporary/furnished).
2. A **location report** from free federal and OpenStreetMap services: public-transport quality class (ÖV-Güteklasse A–D), modelled road and rail noise in dB(A) at the building, morning commute to each of your places, nearest stops, the building register entry (year built, storeys, heating) and nearby shops/parks/schools. Your noise, transit-class and commute limits are applied here.
3. **Local market comparables**: the median CHF/m² of similar listings already collected within 1.5–6 km, and where this one sits against them.
4. One cheap AI call: is it the right kind of home, and your text questions (balcony, lift, …).
5. **Photo markers** (optional): up to six photos sent to a vision model, which rates condition, kitchen, bathroom and light and lists visible red flags. Set `vision_model` (e.g. `google/gemini-2.5-flash` on OpenRouter) to turn it on.
6. The judge: a fair price and a 0–100 rating for location, the home itself and overall, with pros and cons — without seeing the asking price.

A listing passes when it is the right kind of home, every required question holds and its rank reaches the threshold. Passed homes are alerted with rent, size, rank and the shortest commute.

**The Map tab** shows a hunt's listings over base maps and overlays from the countries they are in (OpenStreetMap and Esri aerial everywhere; in Switzerland also road and rail noise and public-transport quality classes), plus a price-per-m² layer. The detail view shows the photo gallery, why it passed or failed, the location report with the noise level against the WHO guideline and the Swiss limit, the market position, the listing's history and a mini-map with your places.

**Config keys:** `vision_model` (Settings → AI models), `image_analysis_max_images` (Settings → Evaluation), `geo_lookups_enabled` (Settings → Location), `overpass_url` (file only).

**Homegate, ImmoScout24 and Comparis alerts (optional fallback).** All three block scraping, and most of their inventory is already picked up directly via ImmoStreet, RealAdvisor and Flatfox. If you still want saved-search alert emails as an optional fallback, point them at a dedicated mailbox, enter it under **Settings → Listing alert emails** (for Gmail: an App password, not the account password), switch the `comparis` / `homegate` / `immoscout24` sources on in the hunt, and tick what your alert already filters for (balcony, not ground floor). The mailbox is read every minute or so while alerts keep arriving and every 5 minutes when quiet, read-only. Alert listings carry an address, rent, rooms, m² and usually one photo, so they get the full location report and price comparison; a Homegate/ImmoScout24 alert is linked to the richer ImmoStreet, RealAdvisor or Flatfox copy when one exists. Config: `mail_alert_user`, `mail_alert_password` (or `MAIL_ALERT_PASSWORD`), `mail_alert_imap_host`.

---

## The screens

- **Hunts** (start) — a card per hunt: new passes since you last looked, the best of them, passes today and a health line. **+ New hunt** and **Describe a hunt** are here.
- **A hunt** — five tabs:
  - **Inbox**: the passes (or any state: new, failed, rejected, near misses, shortlisted, dismissed), with filters generated from the hunt's columns, saved views and the columns you choose per row. Keys: J/K to move, S shortlist, D dismiss, U unpass; swipe on a phone.
  - **Map**: the same listings on a map (see [Finding a home](#finding-a-home)).
  - **Shortlist**: a board — contacted, viewing, applied, done — with notes.
  - **Pipeline**: each step's last 7 days (reached, filled, stopped and why), AI calls and cost, the calibrator with its replay preview, **Re-judge all**, and the search terms' scores.
  - **Settings**: see [Hunts](#hunts).
- **Activity** — what every source is doing (state, gap, next query, queries in the last hour against its cap), the action log, AI spend, and the live log.
- **Settings** — places, alert devices, the alert mailbox, marketplace switches, appearance, most of `config.yaml`, and the MCP link and sign-out. Fields only read at startup are marked *restart required*; `host`, `port` and `database_path` stay in the file.

Prompt templates are seeded defaults stored in the database; an edited one (through `/api/prompts`) is kept across restarts.

---

## Project layout

```
src/dealcourier/
├── main.py               entry point: config → db → logging → prompts → pipeline workers → scheduler → web
├── config.py             Config dataclass, YAML load, comment-preserving writes
├── settings.py           runtime settings in the DB (shop toggles, pause)
├── users.py              users, ownership and scoping, MCP tokens, places
├── intake.py             the one writer: listings, versions, events, entities, hunt matching
├── connectors/           one class per source (tutti, anibis, ricardo, ebay, kleinanzeigen, flatfox, immostreet, realadvisor, immobilier, mailbox)
├── geo/                  geo providers: global (GeoNames, Photon, OSRM, OSM) and CH (geo.admin, …)
├── pipeline/             components, rules, AI steps, decide + calibration, presets, hunt config
├── realestate/           location report, market comparables, photos, alert-mailbox polling
├── scheduler/            one thread per connector (pacing, fair share, action log), term scoring
├── ai/                   OpenAI-compatible client, prompts, term generation and hunt drafting
├── db/                   models, engine (WAL, migrations), hunts.py (each hunt's own table)
├── data/                 bundled GeoNames CH+LI postcodes (CC BY 4.0)
├── notifications/        web push alerts (push.py)
├── mcp_server.py         hunt tools for Claude (MCP), mounted at /mcp/<token>
└── web/
    ├── app.py            FastAPI app, sign-in gate, routers, /static, PWA manifest
    ├── routers/          hunts (workspace), search_items (hunt settings), settings, scheduler, prompts, logs
    └── frontend/         index.html + plain JS/CSS, no build step
scripts/                  update_postcodes.py, tunnel.ps1
tests/                    pytest suite (no network or API key required)
```

Each hunt has its own table, `hunt_<id>`: a row per listing it matched, with its state, your triage and a column per pipeline output and metric. Listings themselves are shared. The design and its history are in [docs/v3-roadmap.md](docs/v3-roadmap.md).

**The frontend is plain HTML/CSS/JS with no build step.** The scripts are classic scripts, not ES modules, because the markup uses inline `onclick` handlers that need functions on the global scope; `index.html` loads them in dependency order: `utils.js` first, then one file per screen (`start`, `workspace`, `map`, `pipeline`, `huntsettings`, `activity`, `alerts`, `settings`), and `app.js` (routes and boot) last. Every colour is a token in `themes.css`.

---

## Notifications

Passed listings are pushed to your phone as **web push** alerts: the dashboard, installed as an app, shows them like any other app's notifications. No Discord, no extra app, no account anywhere.

### Setting it up

Push needs the dashboard on a public HTTPS address (the Cloudflare tunnel, `scripts/tunnel.ps1`); `localhost` works for trying it on the same machine.

- **iPhone / iPad** (iOS 16.4 or newer): open the dashboard in Safari, tap *Share* → **Add to Home Screen**, open DealCourier from the Home Screen and sign in there (it keeps its own sign-in). Then **Settings** → **Alerts** → **Turn on here** and allow notifications. iOS offers push to web pages only inside a Home Screen app.
- **Android**: open it in Chrome and turn alerts on under **Settings** → **Alerts**. Installing it (*Add to Home screen*) is optional.
- **A desktop browser**: the same, in Chrome, Edge, Firefox or Safari.

Then switch on **Alert me** in the Settings of each hunt you want alerts from.

**Send test** sends one to every device you turned on and says how many took it. Each device is listed with a **Remove**; **Turn off here** removes the one you are holding.

### Who gets what

A hunt alerts nobody until you switch on **Alert me** in its Settings; from then on every pass of it is pushed, at once, to every device of yours. The switch is per person: hunts are shared, so everyone picks the hunts that buzz their own phone, and a friend's hunt never buzzes yours unless you follow it. **Settings → Alerts** lists the hunts alerting you. There are no alert thresholds: to get fewer, tighten the hunt (or set a passes-per-day target). Re-judged listings are not alerted again. A pass with no device to tell is not marked as alerted; the Alerts card counts them.

An alert waits up to a day for a phone that is off. Tapping it opens the listing in its hunt (marked seen, one swipe from the shortlist); on Android an **Open on tutti** (or whichever source) button goes straight to the listing.

### What an alert looks like

Deliberately compact — these are read on a lock screen:

> **De'Longhi Pinguino mobile Klimaanlage**
> 250 CHF · 2.4x value · 12 km

Unknown values are left out rather than shown as "N/A". A home shows rent, rooms, m², rank and the shortest commute instead. Android also shows the listing's photo; iOS shows the app icon only.

### How it works

`notifications/push.py` encrypts each alert for each device and posts it to that device's push service (Apple, Google, Mozilla, Microsoft — only those are accepted as endpoints), signed with this server's VAPID key (`vapid_private_key` in `config.yaml`, generated on first use). The page side is `static/js/alerts.js` and the service worker `/sw.js`, which only shows and opens alerts: no caching, so it can never serve a stale page. A device whose subscription its push service has forgotten is removed; the app sends its subscription again every time it is opened, so a phone that once said yes keeps getting alerts. Replacing the VAPID key orphans every device until the app is next opened on it.

---

## Troubleshooting

- **"api_key not configured" in logs** — `api_key` is empty. Set it in `config.yaml` or `.env`. Remember `config.yaml` (not `config_init.yaml`) is the live file.
- **AI calls fail with HTTP 401/404** — wrong `base_url` or model id for your provider. Double-check the model id format (OpenRouter needs `vendor/model`).
- **No listings appear** — no enabled hunt uses an enabled source, or the scheduler is paused. Check the Activity screen.
- **Ricardo is slow** — expected: it rate-limits aggressively, so it is asked at most every 30 s and about 90 times an hour.
- **"This database predates v3"** — a v1.2 database: v3 uses a new schema and does not migrate v1.2 databases directly. Back up and move `data/dealcourier.db` aside to start fresh on v3.
- **No alerts on an iPhone** — turn them on inside the Home Screen app, not in a Safari tab, and check *Settings → Notifications → DealCourier* on the phone. **Send test** says whether the push service took it.
- **Port already in use** — change `port` in `config.yaml` or set `DEALCOURIER_PORT`.
- **Rotating secrets** — `config.yaml` and `.env` are gitignored, but if you ever committed a key historically, rotate it immediately.

---

*DealCourier is a personal project. Use scraping responsibly and respect each marketplace's terms of service.*

---

## Data attribution

Postal-code coordinates come from [GeoNames](https://www.geonames.org/), used under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The bundled extracts live in
`src/dealcourier/data/postcodes/` and can be regenerated with
`python scripts/update_postcodes.py`. Geocoding by [Photon](https://photon.komoot.io/) and
routing by the [FOSSGIS OSRM servers](https://routing.openstreetmap.de/), both on
[OpenStreetMap](https://www.openstreetmap.org/copyright) data (ODbL).
