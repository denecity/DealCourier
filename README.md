# DealCourier

Automatically scrapes the Swiss marketplaces **tutti.ch**, **ricardo.ch** and **anibis.ch** for items you want, uses an AI model to estimate each listing's fair market value, filters by your rules, and pings you on Discord the moment a good deal appears — so you can be the first to react.

It also hunts for **flats, houses and WG rooms** on **flatfox.ch**, **realadvisor.ch** and tutti.ch, and judges each one on where it is (commute, noise, public transport, building), what it costs per m² against its neighbours, and what its photos show. See [Finding a home](#finding-a-home).

The interface is a self-hosted web dashboard (no cloud, no phone app). You run it on your own machine and open it in a browser.

```
2024 Denis Titov  ·  dtitov@ethz.ch
```

---

## Table of contents
1. [How it works](#how-it-works)
2. [Prerequisites](#prerequisites)
3. [Initial startup (for users)](#initial-startup-for-users)
4. [Configuration reference](#configuration-reference)
5. [Setting up a product search](#setting-up-a-product-search)
6. [Finding a home](#finding-a-home)
7. [The dashboard tabs](#the-dashboard-tabs)
8. [Project layout](#project-layout)
9. [Notifications](#notifications)
10. [Troubleshooting](#troubleshooting)

---

## How it works

1. You describe what you're hunting for as a **Search Item** in the web UI (e.g. "RTX 4060").
2. The AI generates a large pool of **search-term variations** (brand names, misspellings, German/English, colloquial terms). The pool is generated once and kept, so each term can build up a track record.
3. Every run, each marketplace is given a slice of that pool, sampled by how many *relevant* listings each term has actually turned up on that marketplace. Marketplaces are scraped concurrently, and every new listing is stored in a local SQLite database and queued for evaluation the moment it's found — not at the end of the run.
4. Each new listing is sent to the AI, which returns whether it's even the right kind of product, an estimated fair value (CHF), a confidence score, detected included components, and the result of any custom filters you defined.
5. Listings that pass your price / profit / value-factor / custom-filter thresholds are marked **passed**.
6. Passed listings trigger a **Discord webhook** notification (if configured) with price, estimated value, profit, value factor, distance from your location and a link.

Everything runs locally. The only thing that leaves your machine is the listing text sent to your AI provider for valuation, and the Discord webhook call.

---

## Prerequisites

- **Python 3.11 or newer.** Check with `python --version` (Windows) / `python3 --version` (macOS).
- An **AI API key** from any OpenAI-compatible provider. DealCourier does not care which vendor — see [Configuration reference](#configuration-reference). The defaults assume [OpenRouter](https://openrouter.ai) because one key gives you access to hundreds of models (including free ones).
- *(Optional)* a **Discord webhook URL** for push notifications.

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
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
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

> **First run note:** the scheduler starts but does **not** scrape immediately — the first cycle runs one interval later. After creating your first Search Item, go to the **Schedule** tab and click **Run Scrape** to kick one off right away.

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
| `search_item_model` | Model id for the **Generate with AI** search-item builder. Runs once per new hunt and writes a whole config plus a long knowledge base, so this is the one worth spending on. Empty = reuse `terms_model` | `anthropic/claude-opus-5` |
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

**How the key is read** (`src/dealcourier/config.py`): on startup `load_config()` reads `config.yaml` with PyYAML, maps each key onto the `Config` dataclass, resolves `${VAR}` references from the environment, then applies environment overrides (`API_KEY`, `BASE_URL`, `DISCORD_WEBHOOK_URL`, `DEALCOURIER_HOST/PORT/DB`). `python-dotenv` loads `.env` first. The single provider client (`src/dealcourier/ai/providers/openai_compatible_provider.py`) is built once from `api_key` + `base_url` and reused for every call; only the `model` field changes between the eval pass (`default_model`), term generation (`terms_model`), and search-item generation (`search_item_model`).

**Cost tip:** because all calls go to one OpenAI-compatible backend, you can pick any cheap model for the bulk eval pass and a smarter one for term generation — both billed by the same provider. Search-term generation runs once per scrape cycle per search item (cheap), while every new listing triggers one eval call (the cost driver), so keep `default_model` cheap.

### Would an OpenRouter key work "exactly as well"?
Yes — and that's now the default. OpenRouter speaks the OpenAI Chat Completions API, so DealCourier treats it like any other OpenAI-compatible backend. The only thing to watch is the **model id format**: OpenRouter expects `vendor/model` (e.g. `z-ai/glm-5.2`, `deepseek/deepseek-chat`), whereas a direct OpenAI/DeepSeek key uses bare model names. Set `base_url` and the model ids to match your provider and it just works.

### Location
`home_postcode` (default `"8001"`, Zurich HB) — every listing's distance is measured from this Swiss postcode. Distances come from a bundled GeoNames dataset of all ~3,375 Swiss and Liechtenstein postal codes (`src/dealcourier/data/swiss_postcodes.csv`), so no network call or API key is involved. A postcode that isn't in the dataset (a German or French border town, say) yields **no** distance rather than a guessed one — it shows as `-`.

Refresh the dataset with `uv run python scripts/update_postcodes.py`. After changing `home_postcode`, run `uv run python scripts/recompute_distances.py` to re-measure listings already in the database.

### UI
`theme` — the dashboard colour theme, one of `midnight` (default dark), `daylight` (light), `vaporwave`, `cottoncandy`, `matrix`, `sepia`, `cyberpunk`, `abyss`. Pick it from the dropdown in the top-right of the dashboard and it's written straight back to `config.yaml`, so the choice follows you across browsers and machines instead of living in one browser's local storage. Edit the key by hand if you prefer; the UI picks it up on next load.

### Server
`host` (`0.0.0.0` = expose on LAN), `port` (default `8000`), `database_path`, `log_file`, `log_level`.

### Scheduler
`scrape_interval_minutes` (default `60`), `eval_workers` (default `2`). The interval is normally set from the **Schedule** tab, which persists it across restarts and shows the value the scheduler is actually running at. The first cycle fires one interval after startup, not immediately.

The Schedule tab also has a real **pause/resume**, likewise persisted — a paused schedule stays paused across a restart rather than quietly resuming.

`eval_workers` is the number of background threads that evaluate listings **while scraping is still running** — listings are queued the moment they're inserted, so the AI works through tutti's results while ricardo is still sleeping between its rate-limited requests. Raise it only if your provider's rate limit allows more concurrent requests; each worker is one in-flight AI call.

### Scraper tuning
Per-marketplace request delays and term limits. Defaults are polite to avoid rate limiting. Ricardo in particular needs a long delay (`ricardo_delay_seconds: 30`).

| Key | Meaning | Default |
|---|---|---|
| `parallel_platforms` | Scrape a search item's marketplaces concurrently. A cycle then takes as long as the slowest one instead of the sum. Concurrency is *between* marketplaces only — never within one, so the per-site delays are still honoured | `true` |
| `platform_time_budget_minutes` | Roughly how long one marketplace may spend on one search item. Decides how many terms get sampled from the pool: `budget / (delay + measured request time)`. `0` = query the whole pool | `20.0` |
| `term_tail_min_yield` | Stop querying once the terms left are expected to turn up fewer than this many relevant listings between them. Terms without a track record are never trimmed. `0` = always query the full budget | `0.25` |

**Ricardo auctions.** Whether auctions and free listings are kept is set **per search item** (the *Include auctions* / *Include free* checkboxes), not globally. Auctions are registered regardless of how far out they end — a lot ending in three weeks is exactly what you want on the radar early — but `ricardo_auction_min_hours` (default `12`) drops any auction ending sooner than that, since there's no point being notified about something you can't realistically bid on in time. Set it to `0` to keep everything that hasn't already ended. Listings that are *both* an auction and a Sofortkauf count as buyable, so they survive even with auctions turned off. Note that an auction's recorded price is its *current bid*, so a long-running auction's value factor is optimistic and will decay as bids come in.

### Which search terms actually work
A term that finds nothing still costs a query — 30 seconds of every run on ricardo. So DealCourier scores each `(search item, marketplace, term)` combination and spends its query budget on the ones that pay.

- **The reward is relevance, not volume.** A broad term committing 200 listings of the wrong product ranks *below* a precise one committing 20 of the right one. That's what the AI's `is_relevant` verdict is for; deal quality is deliberately excluded, since a bad price is a property of the market that day, not of the term.
- **Old evidence decays**, so a term that stopped working stops being picked, with a half-life of about seven runs.
- **Selection is weighted random sampling, not a ranking.** A deterministic top-N would lock onto whatever won first.
- **Nothing gets permanently buried.** Terms without enough runs to have a real score are always queried, and a share of every run re-tests whatever has gone longest without being tried — so a term that was dead last month can come back when the market shifts.

Expect roughly a day at the default hourly cadence before the scores mean much; until then everything is treated as untested and simply queried. Open **Search Config → Effectiveness** on any search item to see the per-term numbers.

### Notifications (Discord)
`discord_enabled`, `discord_webhook_url`, plus optional gating filters: `discord_min_value_factor`, `discord_min_profit`, `discord_max_distance_km`. See [Notifications](#notifications).

### Testing
`uv sync --group dev` then `uv run pytest`. The suite covers the scrape cycle's per-run counters, the per-item filters, scraper parsing, the config writer, and schema migrations from the previous release — no network or API key needed.

---

## Setting up a product search

Go to the **Search Config** tab → **+ New Search Item**. A modal opens with the following fields.

### Let the AI fill it in

The fastest way to set one up is the **✦ Generate with AI** button at the top of the modal. Describe the hunt in plain language — *"I want to flip mechanical sewing machines, mostly Bernina and Pfaff, budget up to 400 CHF, only working machines"* — and the AI writes **every** field below: name, platforms, both search-term prompts and counts, price/profit/factor thresholds, the evaluation hint, the custom filters, and a full markdown Knowledge Base with brand tiers and typical Swiss used prices.

Nothing is saved automatically. The draft lands in the form for you to review and edit, and you save it like any other item. It takes up to a minute, since it writes several hundred words of knowledge base, but it's a single call that runs once per new hunt — so point `search_item_model` in `config.yaml` at the best model you have access to. Left empty it falls back to `terms_model`, then `default_model`.

### Fields

| Field | What it means |
|---|---|
| **Name** | The product you're hunting, e.g. `RTX 4060`. Always included as a search term verbatim. |
| **Platforms** | Which marketplaces to scrape for this item: Tutti, Ricardo, Anibis. (Independent of the global shop toggles in the Schedule tab — a shop must be enabled *globally* and *on the search item* to be scraped.) |
| **Specific Search Prompt** | Free-text guidance for generating **specific** search terms (exact model numbers, variants). E.g. *"Include OC / Ti variants and the laptop GPU suffixes."* |
| **General Search Prompt** | Guidance for **general**/broader terms (categories, synonyms, misspellings). E.g. *"Include 'Grafikkarte', 'GPU', 'nvidia 4060'."* |
| **Specific / General Terms Count** | How many terms of each kind the AI should generate. More terms = broader coverage but slower scrapes. Defaults `50`/`50`. |
| **Min Price / Max Price (CHF)** | Hard price bounds applied *before* the AI is called (saves tokens on obviously out-of-range listings). |
| **Min Profit (CHF)** | Only listings whose `estimated_value − price` is at least this are marked passed. |
| **Min Value Factor** | Only listings whose `estimated_value / price` is at least this are marked passed. `1.5` = item is worth ≥1.5× the asking price. |
| **Include → Auctions** | On by default. Off drops **auction-only** listings. A Ricardo listing that is *both* an auction and a Sofortkauf is always kept — you can buy it outright, so it isn't really an auction from your side. |
| **Include → Free items** | Off by default. On keeps listings priced at 0 CHF (*Gratis*, *zu verschenken*). These are scraped either way; this decides whether they survive filtering. |
| **Evaluation Hint** | Extra context appended to every eval call for this item. E.g. *"Desktop GPU only; typical new price ≈ 300 CHF; full value only with original box."* |
| **Knowledge Base** | Long-form reference material (markdown) prepended to every eval call. Great for niche categories where the model needs brand tiers, model lineups, condition guides, typical used prices. Because it's a stable prefix reused across every listing for this item, providers with prefix caching serve it at the cheap cache-hit rate after the first call. |
| **Custom Filters (one per line)** | Yes/no questions the AI answers per listing. Each must produce `{"passed": bool, "reason": "..."}`. A listing passes only if **every** filter passes. E.g. `Is this a standalone desktop GPU? Return true if yes.` / `Is this a laptop? Return false.` |

### A smart way to set them up

1. **Start narrow, then broaden.** Begin with one marketplace (Tutti is the fastest/cheapest to scrape) and modest term counts (specific `30`, general `20`). Once you see good results, add Ricardo/Anibis and raise counts.
2. **Always set Min/Max Price.** It's a free pre-filter that skips the AI call entirely for out-of-range listings. Use a generous band (e.g. 50–1500 CHF for a GPU) so you don't miss bundles.
3. **Set Min Value Factor around 1.3–1.5** to surface actual deals, not fairly-priced items. Combined with **Min Profit** (e.g. 50 CHF) so you only get pinged for things worth the hassle.
4. **Fill the Knowledge Base for niche items.** For mainstream goods the model already knows fair value; for specialist gear (sewing machines, audio gear, bike groupsets) paste a short markdown cheat-sheet of brand tiers and typical used prices. This dramatically improves valuation accuracy.
5. **Use Custom Filters to kill common false positives.** Searching "4060" will surface laptops with a 4060, phones, etc. Add filters like *"Is this a standalone GPU? true if yes."* and *"Is this a whole laptop or PC? return false."*
6. **Keep the Evaluation Hint short and specific** — the Knowledge Base is for the long stuff. The hint is for per-listing rules.
7. **Tune term counts to the marketplace.** Ricardo rate-limits hard, so high term counts make cycles very long. Keep `ricardo_max_terms` low (e.g. `10–20`) or leave `0` and control via the per-item counts.

After saving, click **Regenerate Terms** to preview what the AI came up with, then head to the Schedule tab and hit **Run Scrape**.

---

## Finding a home

**Hunts → New hunt → Home.** A home hunt has no search terms: it is one or more **areas** (a place and a radius), a few bounds (offer type, flat/house/WG room, rooms, price, living area), the **places that matter** to you (work, university — used for commute times), and how strict the judgement is. The full design and the source research are in [docs/real-estate-spec.md](docs/real-estate-spec.md).

**Sources.** Flatfox (public JSON API, exact coordinates, full photo galleries), RealAdvisor (an aggregator that also carries Homegate and ImmoScout24 listings) and tutti's real-estate category (private sublets and WG rooms). Homegate, ImmoScout24, Comparis and Newhome put a bot challenge in front of their pages; DealCourier does not try to get around that, and gets their listings through the two aggregators instead. The same flat seen on two sources is linked and judged once.

**What each listing gets**, cheapest first, so a flat that is too expensive never costs a lookup and one on a motorway never costs a token:

1. Hard bounds from the hunt (price, rooms, area, area radius, temporary/furnished).
2. A **location report** from free federal and OpenStreetMap services: public-transport quality class (ÖV-Güteklasse A–D), modelled road and rail noise in dB(A) at the building, morning commute to each of your places, nearest stops, the building register entry (year built, storeys, heating) and nearby shops/parks/schools. Your noise, transit-class and commute limits are applied here.
3. **Local market comparables**: the median CHF/m² of similar listings already collected within 1.5–6 km, and where this one sits against them.
4. **Photo analysis** (optional): up to six photos sent to a vision model, which rates condition, kitchen, bathroom and light and lists visible red flags. Set `vision_model` (e.g. `google/gemini-2.5-flash` on OpenRouter) to turn it on.
5. One evaluation call that weighs all of the above with your priorities: fair price, a 0–100 score, pros and cons, and your must-have questions (balcony, lift, …), answered from the attributes, the text and the photos.

A listing passes when it is the right kind of home, its score clears the hunt's minimum and every question passes. Passed homes are alerted on Discord with rent, size, score and the shortest commute.

**The Homes tab** is a triage view like Deals, with a list/map toggle. The map uses swisstopo base maps (grey, colour, aerial) and can overlay road and rail noise, public-transport quality classes, and a price-per-m² layer built from every listing collected. Markers are coloured by score and sized by value. The detail pane shows the photo gallery, the location report with the noise level against the WHO guideline and the Swiss limit, the market position, the photo analysis and a mini-map with your places.

**Config keys:** `flatfox_delay_seconds`, `realadvisor_delay_seconds`, `vision_model`, `image_analysis_max_images`, `geo_lookups_enabled`, `overpass_url` — all editable under **Settings → Real estate**.

**Homegate, ImmoScout24 and Comparis alerts.** All three block scraping, but all send saved-search alert emails. Point them at a dedicated mailbox, enter it under **Settings → Listing alert emails** (for Gmail: an App password, not the account password), switch the `comparis` / `homegate` / `immoscout24` sources on in the hunt, and tick what your alert already filters for (balcony, not ground floor). The mailbox is read every 5 minutes, read-only. Alert listings carry an address, rent, rooms, m² and usually one photo, so they get the full location report and price comparison; a Homegate alert is linked to the full Flatfox copy when one exists. Config: `mail_alert_user`, `mail_alert_password` (or `MAIL_ALERT_PASSWORD`), `mail_alert_imap_host`, `mail_alert_poll_minutes`.

---

## The dashboard tabs

- **Listings** — Every scraped listing, with filters by **search item** (so hunting product A doesn't surface product B — each card is also badged with the item that found it), platform, pass/fail status, price range, **max distance in km**, and **max hours until auction end**; sortable by date/price/estimated value/value factor/confidence/distance. The distance filter is strict — a listing with no known distance is not shown as "within X km". The auction filter only bounds things that actually have a deadline: Sofortkäufe and classifieds stay visible (nothing is expiring on them), auctions ending later than the threshold are hidden, and auctions that already ended are dropped. Each card shows the AI's reasoning, components detected, and a link to the listing. Use **Unpass** on a card to manually throw out a listing the AI wrongly accepted.
- **Search Config** — Create / edit / delete Search Items (see above). **✦ Generate with AI** drafts a complete item — including its Knowledge Base — from a one-line description. **Regenerate Terms** triggers a fresh search-term generation for that item. The cached terms and their last-generated timestamp are shown.
- **Prompts** — Edit the system and user (Jinja2) prompt templates that drive search-term generation, listing evaluation, and AI search-item generation. An edited prompt is tagged **Customized** and is never overwritten by the defaults DealCourier ships with, including across restarts; **Reset** puts it back and re-subscribes it to future default updates. Each prompt also has a **Model** dropdown, populated live from your provider's model list, that sets which model that prompt runs on — `listing_evaluation` → `default_model`, `search_generation` → `terms_model`, `search_item_generation` → `search_item_model`. Selecting one writes the value straight into `config.yaml` (comments and formatting preserved) and takes effect immediately, no restart. Choosing **Inherit** clears the key so it falls back down the chain. Useful for tuning how the AI reasons about value or what JSON it must return. Changes apply on the next scrape/eval cycle. The **Test** button renders a prompt with sample data and shows the AI's raw response.
- **Schedule** — Everything about *when* scraping happens, and what happened. The status card shows Active/Paused, a live countdown to the next run, and the interval as a set of presets (plus a custom box) pre-filled with what the scheduler is really doing. **Run now** triggers an immediate cycle; **Pause schedule** actually pauses it. While a cycle is running, a small progress card appears with an overall bar and one row per marketplace showing how far through its search terms it is — a 30-minute Ricardo scrape is otherwise completely silent. Below: a summary strip (success rate, median duration, new listings, passed/notified over the last 50 runs), a trend chart, and the run history. **Click any run to expand it** for the per-marketplace breakdown — terms used, found, new, relevant, passed, and how long that marketplace took — plus any error.
- **Analytics** — Per search item, selectable from a dropdown. Funnel from scraped to notified, relevance and pass rates, value-factor/confidence/distance distributions, per-marketplace hit rates, runs over time, and best/worst search terms. See [Which search terms actually work](#which-search-terms-actually-work).
- **Settings** — Notifications (webhook, thresholds, test send), **per-hunt Discord channels**, marketplace on/off toggles, and most of `config.yaml`: models, evaluation, location, scraping and per-marketplace tuning. Fields that are only read at startup are marked *restart required*. `host`, `port` and `database_path` stay in the file — changing where the process binds from a page it is serving can only half-apply.
- **Products** — The auto-built product knowledge base. As listings get evaluated, detected components and their values are aggregated here into a running reference of market prices and value trends. This is the same knowledge the eval pass consults via `get_product_context`.
- **Logs** — Live, filterable log stream (by level and free-text search) with an auto-scroll toggle. Mirrors what's written to `logs/dealcourier.log`. Lines from a background evaluation worker are tagged with the thread that produced them (`eval-1`, `eval-2`), so concurrent evaluations can be told apart. `log_level` in `config.yaml` controls verbosity here and on the console; the console output is colour-coded by level and subsystem.

---

## Project layout

```
src/dealcourier/
├── main.py               entry point: config → db → logging → eval workers → scheduler → web
├── config.py             Config dataclass, YAML load, comment-preserving writes
├── settings.py           runtime settings in the DB (shop toggles, scrape interval)
├── timeutil.py           utc_now(); every stored datetime is naive UTC
├── distance.py           postcode → km from home_postcode
├── data/                 bundled GeoNames CH+LI postcode dataset (CC BY 4.0)
├── ai/
│   ├── client.py         single_message(): one chat completion → parsed JSON
│   ├── evaluator.py      scores a listing and applies the filters
│   ├── generation.py     writes config: search terms, full search-item drafts
│   ├── prompts.py        DEFAULT_PROMPTS, seeding, reset
│   └── providers/        OpenAI-compatible backend (any vendor)
├── scrapers/             base (shared price parsing) + tutti / ricardo / anibis
├── db/                   SQLAlchemy models, engine (WAL), column migrations
├── scheduler/
│   ├── runner.py         APScheduler jobs: scrape → queue → notify
│   └── eval_queue.py     worker pool evaluating listings during the scrape
├── knowledge/products.py auto-built product price knowledge
├── notifications/        Discord webhook
└── web/
    ├── app.py            FastAPI app, router registration, /static mount
    ├── routers/          dashboard, search_items, settings, prompts, scheduler, logs
    └── frontend/
        ├── templates/index.html   markup only
        └── static/css, static/js  one JS file per panel, see below
scripts/                  update_postcodes.py, recompute_distances.py
tests/                    pytest suite (no network or API key required)
```

**The dashboard is plain HTML/CSS/JS with no build step** — FastAPI serves the files directly. The scripts are *classic* scripts, not ES modules, because the markup uses inline `onclick` handlers that need functions on the global scope. That makes load order significant, and `index.html` lists them in dependency order:

| File | Role |
|---|---|
| `core.js` | Shared globals (`API`, `currentPage`). Must load first. |
| `utils.js` | `esc`, date/duration helpers, `closeModal` |
| `theme.js` | Theme list and picker |
| `listings.js` / `search-items.js` / `prompts.js` / `schedule.js` / `products.js` / `logs.js` | One file per dashboard tab |
| `main.js` | Tab switching, stats bar, boot. **Must load last** — its init calls depend on every other file. |

If you add a script, add it to the list at the bottom of `index.html`, before `main.js`.

---

## Notifications

Passed listings are pushed to a **Discord channel** via a webhook.

### Setting it up

1. In Discord: channel → *Edit Channel* → *Integrations* → *Webhooks* → *New Webhook* → **Copy Webhook URL**.
2. In the dashboard, open the **Schedule** tab → **Notifications** card.
3. Paste the URL into **Webhook URL**, flip **Enabled** on, hit **Save**.
4. Hit **Send Test**. A message should appear in the channel within a second.

The URL is a bearer credential — anyone holding it can post to your channel. It's stored in `config.yaml` (gitignored), masked in the UI after saving, redacted in the logs, and **never sent back to the browser**; the dashboard only ever learns whether *a* webhook is configured. If you'd rather keep it out of the config file entirely, set `DISCORD_WEBHOOK_URL` in `.env` instead — environment variables win over the file.

### Status badge

The card's badge says exactly why nothing is arriving:

| Badge | Meaning |
|---|---|
| **No webhook** (red) | No URL configured. |
| **Disabled** (yellow) | URL is set but `discord_enabled` is off — nothing will send. |
| **Active** (green) | Working. Shows how many passed listings are queued for the next cycle. |

**Send Test** deliberately ignores the thresholds below — it checks the webhook itself, not your filter settings, and reports Discord's actual response (401 revoked, 404 deleted, 429 rate-limited).

### Thresholds

`min_value_factor`, `min_profit` and `max_distance_km` gate which passed listings are worth a push (`0` = off for each). They're **strict about unknowns**: if you set a 25 km bound and a listing's location can't be resolved, it is *not* notified, because it isn't known to qualify. Same for profit when the AI produced no estimated value.

### What an alert looks like

Deliberately compact — these are read on a phone, and an alert that fills the screen is worse than one you can scan:

> **[De'Longhi Pinguino mobile Klimaanlage](#)**
> **250 CHF**  ·  2.4x value  ·  12 km

The title links straight to the listing and the photo sits alongside as a thumbnail. Colour-coded by value factor (green ≥2×, orange ≥1.5×, blue otherwise). Unknown values are left out rather than shown as "N/A".

Estimated value, profit, confidence, platform, location and the AI's reasoning are all one tap away in the dashboard, so they're not repeated here.

---

## Troubleshooting

- **"api_key not configured" in logs** — `api_key` is empty. Set it in `config.yaml` or `.env`. Remember `config.yaml` (not `config_init.yaml`) is the live file.
- **AI calls fail with HTTP 401/404** — wrong `base_url` or model id for your provider. Double-check the model id format (OpenRouter needs `vendor/model`).
- **No listings appear** — no enabled Search Items, or all globally-enabled shops are off. Check the Schedule tab.
- **Ricardo cycles are very slow** — that's expected; Ricardo rate-limits aggressively. Lower `ricardo_max_terms` or the per-item term counts.
- **Port already in use** — change `port` in `config.yaml` or set `DEALCOURIER_PORT`.
- **Rotating secrets** — `config.yaml` and `.env` are gitignored, but if you ever committed a key historically, rotate it immediately.

---

*DealCourier is a personal project. Use scraping responsibly and respect each marketplace's terms of service.*

---

## Data attribution

Postal-code coordinates come from [GeoNames](https://www.geonames.org/), used under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The bundled extract lives at
`src/dealcourier/data/swiss_postcodes.csv` and can be regenerated with
`python scripts/update_postcodes.py`.
