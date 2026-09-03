# Handoff: DealCourier UI Redesign

## Overview

DealCourier is a self-hosted tool that scrapes the Swiss marketplaces **tutti.ch**, **ricardo.ch** and **anibis.ch** for items the user wants, has an LLM judge each listing (is it the right product? what is it worth?), and pushes anything that clears the user's thresholds to Discord.

This is a **full redesign of the web frontend**. Backend functionality is unchanged — the scraping engine, AI evaluation, term-scoring sampler, scheduler, and notification pipeline all stay as they are. What changes is the information architecture and the entire visual language.

### The IA change (the important part)

The existing frontend has **8 flat tabs** — Listings, Analytics, Search Config, Prompts, Schedule, Products, Logs, Settings — organised by *system component*. The consequence: the central domain object (a "search item" — one thing you are hunting for) is smeared across six of those tabs. Answering "how is my sewing-machine hunt doing?" means visiting four tabs and re-picking the item in each.

The redesign reorganises around **intent**, with two primary objects:

| New screen | Absorbs from old UI | Purpose |
|---|---|---|
| **Deals** | Listings | Triage inbox: queue + one deal detail, keyboard-driven |
| **Hunts** | Search Config + Analytics + term data + per-item webhook | One row per hunt; drill into a hunt for Health / Terms / Settings |
| **Engine** | Schedule + Logs | What the scraper is doing now, what it did, live log in the margin |
| **Settings** | Settings + Prompts + Products(→"Market prices") | Global config only |

Terminology change throughout: a "search item" is now called a **hunt**.

---

## About the Design Files

`DealCourier Redesign v2.dc.html` is a **design reference created in HTML**. It is a prototype that shows intended look, layout, and behaviour. It is **not production code to copy**.

It is authored in a bespoke component format (a `<x-dc>` template with `{{ }}` holes plus a logic class, driven by the bundled `support.js` runtime). **Do not try to port that format.** Read it for exact values — hex codes, pixel sizes, font weights, copy — and rebuild the screens in the target environment.

### Target environment

The existing DealCourier frontend lives at:

```
src/dealcourier/web/frontend/
  templates/index.html
  static/css/app.css          # layout + components
  static/css/themes.css       # colour variables only
  static/js/{main,listings,analytics,search-items,schedule,settings,prompts,products,theme,utils}.js
```

It is **server-rendered Jinja + vanilla ES5-ish JS, no build step, no framework**. Data comes from FastAPI routers under `src/dealcourier/web/routers/`.

Two valid paths — pick one and say which:

1. **Stay vanilla (recommended for continuity).** Keep the no-build architecture. Rewrite `index.html` for the new 4-screen shell, rewrite `app.css`, replace `themes.css` with the two-theme token set below, and restructure the JS modules to match the new screens (`deals.js`, `hunts.js`, `hunt-detail.js`, `engine.js`, `settings.js`). This preserves the "clone and run" property of the project.
2. **Introduce a framework** (React/Svelte + Vite) if the user wants component reuse and is willing to add a build step. The screens map cleanly to components.

Either way: the CSS variable discipline in the existing `themes.css` is good and should be preserved — **never hardcode a colour in component CSS, always reference a token.**

---

## Fidelity

**High-fidelity.** Final colours, typography, spacing, and interaction states. Recreate pixel-accurately, then adapt only where the real data forces it (longer German listing titles, more than 3 marketplaces, etc.).

Two caveats:

- All data in the prototype is **realistic but fabricated**. Do not treat the numbers as real.
- Images are diagonal-hatch placeholders. Real listing thumbnails come from the scraper.

Design canvas is **1440 × 900**. Responsive behaviour below that is **not designed** — see "Responsive" below for the intent.

---

## Design Tokens

Two themes, **Ink** (dark, default) and **Paper** (warm parchment). Every colour is a token. Set `data-theme="dark" | "light"` on the app root.

```css
:root, [data-theme="dark"] {
  /* surfaces, back to front */
  --bg:#0e0d14;        /* app background */
  --rail:#131220;      /* left rail, action bars */
  --sunk:#12111c;      /* deal queue column, log column */
  --card:#191826;      /* panels, cards, table rows on hover */
  --well:#1e1c2b;      /* inside a card: chart tracks, image placeholders */

  /* lines, faint → strong */
  --line-row:#1f1e2c;  /* row separators inside lists */
  --line:#262437;      /* card borders, section rules */
  --line-2:#26243a;    /* rules inside a card */
  --edge:#302e44;      /* input borders */
  --edge-2:#3b3852;    /* button borders */
  --faint:#514e6b;     /* disabled marks, log timestamps */

  /* text, dim → bright */
  --dim:#8b87a4;       /* meta, hints */
  --ter:#9d99b6;       /* uppercase eyebrow labels */
  --sec:#b8b4cc;       /* secondary body */
  --sec-2:#c4c0d6;
  --body:#cec9de;      /* prose */
  --prose:#e2dcee;
  --ink:#f4f0f8;       /* primary text, numbers */
  --ink-rgb:244,240,248;
  --on-ink:#131220;    /* text ON a filled accent button */

  /* accents */
  --mint:#5eead4;   --mint-rgb:94,234,212;
  --peri:#a5b4fc;   --peri-rgb:165,180,252;
  --lilac:#e2b8f5;  --lilac-rgb:226,184,245;
  --peach:#f9c46b;  --peach-rgb:249,196,107;
  --rose:#f4718a;   --rose-rgb:244,113,138;
}

[data-theme="light"] {
  --bg:#f7f4ec; --rail:#f2eee2; --sunk:#f5f2e8; --card:#fffdf6; --well:#ebe5d6;
  --line-row:#efeade; --line:#e8e2d2; --line-2:#e6e0d0; --edge:#ded6c3; --edge-2:#cbc2aa;
  --faint:#b0a68d;
  --dim:#6d6553; --ter:#5c5443; --sec:#4b4435; --sec-2:#40392c;
  --body:#383226; --prose:#2e281f; --ink:#201c14; --ink-rgb:32,28,20; --on-ink:#fbf9f2;
  --mint:#0d6f60;  --mint-rgb:13,111,96;
  --peri:#3f4faa;  --peri-rgb:63,79,170;
  --lilac:#8a3391; --lilac-rgb:138,51,145;
  --peach:#9a5a09; --peach-rgb:154,90,9;
  --rose:#b02a3f;  --rose-rgb:176,42,63;
}
```

The `-rgb` triplets exist so translucent fills can be written `rgba(var(--mint-rgb), 0.13)` — used constantly for selected chips and tinted callouts.

Page surround must follow the theme:

```css
body { margin:0; background:#0e0d14; }
html:has([data-theme="light"]) body { background:#f7f4ec; }
```

### Accent semantics — enforce these, do not decorate

| Token | Means | Examples |
|---|---|---|
| `--mint` | success / passed / cleared / primary action | Passed counts, cleared thresholds, filled primary buttons, active toggles, selected chips, tab underline, `tutti` |
| `--peri` | neutral data series, informational | Confidence bar, "right product" funnel stage, scraped bars, INFO log level, `ricardo` |
| `--lilac` | secondary data series, AI-generative actions | "Failed a filter question", "Describe a hunt", "Propose" (AI edit), `anibis` |
| `--peach` | in-progress / warning / near-miss | Running scrape, unsaved changes, near misses, slow durations, WARN, listings < 6h old |
| `--rose` | failure / destructive / deadline | Failed runs, ERROR, failed filter marks, Delete/Dismiss hover, auction ending soon |

**Marketplace identity colours are load-bearing** and used everywhere a marketplace appears: `tutti` = mint, `ricardo` = periwinkle, `anibis` = lilac. If a fourth marketplace is added it needs its own hue.

### Typography

One family: **Plus Jakarta Sans** (Google Fonts, weights 400/500/600/700/800).

```html
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
```

`font-variant-numeric: tabular-nums` is set once on the app root — every number in the UI is tabular. This matters: prices and factors are read in vertical columns.

| Role | Size | Weight | Tracking |
|---|---|---|---|
| Screen title (Deals, Hunts, Engine, Settings) | 23px | 700 | −0.032em |
| Hunt detail title | 25px | 700 | −0.032em |
| Deal detail title (linked) | 24px | 700 | −0.03em |
| Hero numbers (asking / listed / distance) | 38px | 700 | −0.035em |
| Stat card value | 23px | 700 | −0.03em |
| Hunt stat value | 19px | 700 | −0.03em |
| Queue price | 17px | 700 | −0.03em |
| Wordmark | 16px | 800 | −0.035em |
| Row title / hunt name | 14.5px | 600 | −0.012em |
| Body / controls | 13–13.5px | 400–500 | normal |
| Prose (reasoning, listing text) | 13.5px | 400 | normal, `line-height:1.68`–`1.75` |
| Table cells | 12.5–13px | 400–600 | normal |
| Meta / hints | 11–11.5px | 400 | normal |
| **Eyebrow label** | 10px | 400 | **0.11em, uppercase**, `--ter` |

That eyebrow style is the single most repeated text style in the design — every section and every stat is labelled with it.

### Geometry

- **Radii:** `999px` on every button, chip, pill, badge, and toggle. `10px` cards/panels. `8px` inputs and textareas. `5px` list thumbnails. `4px` funnel bars. `3px 3px 0 0` chart bars.
- **Spacing:** 4px base. Common: gap 5/7/9/12/14px, card padding `16px 18px`, screen padding `20px 28px`, card grid gap 14px.
- **Borders:** 1px everywhere. Cards `--line`, inputs `--edge`, buttons `--edge-2`.
- **No shadows anywhere.** Depth comes from the surface ramp.
- **Chart tracks** are `--well`, filled with an accent.

### Button recipes

```
Primary    background:var(--mint); color:var(--on-ink); font-weight:700;
           padding:9px 19px; border:none; border-radius:999px;
Secondary  background:transparent; color:var(--ink); border:1px solid var(--edge-2);
           padding:9px 16px; hover → border-color + color = relevant accent
Tertiary   same, color:var(--sec)
Destructive hover → border-color:var(--rose); color:var(--rose)
Chip off   border:1px solid var(--edge-2); color:var(--sec); padding:4px 11px
Chip on    border:1px solid var(--mint); background:rgba(var(--mint-rgb),0.13);
           color:var(--mint); font-weight:600
```

### Toggle switch

Track `34×19px` (`32×18px` in dense lists), `border-radius:999px`. Off: `background:var(--edge)`, knob `var(--dim)` at `left:2px`. On: `background:var(--mint)`, knob `var(--on-ink)` at `left:17px` (`16px` when dense). Knob is `15×15px` (`14×14px` dense) at `top:2px`.

---

## Screens

### Left rail — persistent, 176px

`background:var(--rail)`, `border-right:1px solid var(--line)`, full height, `flex-direction:column`.

1. **Header** (`padding:16px 14px 14px`, `border-bottom:1px solid var(--line)`): wordmark "DealCourier", 16px/800/−0.035em, filled with `linear-gradient(96deg, var(--lilac) 0%, var(--peach) 80%)` via `background-clip:text`. Behind it a wash: `radial-gradient(130% 100% at 0% 0%, rgba(var(--lilac-rgb),0.18) 0%, rgba(var(--peri-rgb),0.1) 45%, rgba(var(--mint-rgb),0.05) 72%, transparent 100%)`.
2. **Nav** (scrollable, `padding:8px 6px`): four items — Deals, Hunts, Engine, Settings. Each `padding:7px 9px`, `border-radius:5px`, 13px. Active: `background:var(--line-2)`, `color:var(--ink)`, weight 600. Inactive `--sec`. Hover `background:var(--line-2)`.
   - Deals shows a mint count badge (untriaged count).
   - Hunts shows a dim total count, and **expands into the hunt list** — nested items indented `margin-left:9px; padding-left:8px; border-left:1px solid var(--line-2)`, each 12px with a 5px status dot, truncated name, and per-hunt new-deal count. Clicking one opens that hunt's detail. Disabled hunts render name and dot in `--faint`/`--dim`.
   - Engine shows a peach dot while a scrape is running.
3. **Live scrape card** (bottom, `margin:0 10px 10px`, card surface): peach dot, "SCRAPING" eyebrow, percentage in peach, hunt name, `marketplace · 7/20`, and a 3px progress bar filled `linear-gradient(90deg, var(--mint), var(--peri) 55%, var(--peach))`. This is global on purpose — a silent 30-minute Ricardo run must never be invisible.

### 1 · Deals

Two columns: queue `470px` fixed (`background:var(--sunk)`, right border), detail flexible.

**Queue**

- Title "Deals" 23px/700 + `34 matching · 6 new` in `--ter`.
- Row: pill search input (`border-radius:999px`) + **Filters** button with a mint count badge. Active state: mint border, `rgba(var(--mint-rgb),0.1)` background, mint text.
- **Filter panel** — expands *in flow*, pushing the queue down (an overlay was tried and rejected: you must see the match count change while dragging). `max-height:470px; overflow-y:auto`, card surface, `border:1px solid var(--edge-2)`, radius 10px.
  - Multi-select chip groups: **Hunt**, **Marketplace**, **Verdict** (Passed / Near miss / Right product / Wrong product / Dismissed).
  - Divider, then five range controls, each: eyebrow label + right-aligned bold current value + full-width `<input type=range>` + three tick labels underneath.
    - Listed within — 1h…7d, default 12 hours (value shown in peach)
    - Distance — 5…200 km, default 45
    - Asking price — 0…2000 CHF, default 0–600
    - Min value factor — 1.0x…4.0x, default 1.4x
    - Auction ends within — 1h…any, default any (value in `--dim` when unset)
  - Footer: Sort select (Newest first / Ending soonest / Lowest price / Highest factor / Nearest), then **live match count in mint 700**, then Reset. **No Apply button — filtering is live.**
- Section rule: eyebrow "New since you last looked" + hairline.
- **Deal row** (`padding:13px 20px 13px 17px`, `border-left:3px solid`, `border-bottom:1px solid var(--line-row)`):
  - 46×46px thumbnail, radius 5px.
  - Line 1: title (13.5px/500, ellipsis, **plain text**) · small `↗` link to the marketplace listing (12px, `--dim`, hover mint) · price 17px/700 with " CHF" at 11.5px/500 in `--ter`.
  - Line 2: **age** 12.5px/600 — `ends in 5h` in rose if auction, `3h ago` in peach if ≤6h, else `--sec` — then distance, then marketplace in its identity colour, then right-aligned factor pill (mint border+text if it clears the hunt's bar, else `--edge`/`--dim`).
  - Line 3: `hunt · market ≈ 520 CHF` in `--dim`.
  - Selected: `background:var(--card)`, `border-left-color:var(--mint)`, title `--ink`.

**Detail**

- Header bar: marketplace pill (identity-coloured border + 13% tint + text), hunt name, `· seen 27.07 01:40`, then `2 / 6` and two round ↑ ↓ buttons.
- Body (`padding:24px 26px 30px`, scrolls):
  - Row: 280px photo column (210px main + four 42px thumbs) | flexible text column.
  - **Title is the link** — 24px/700, `border-bottom:1px solid var(--edge-2)`, hover mint, followed by a 15px `↗`.
  - **Three hero numbers**, 38px/700/−0.035em, separated by 1px vertical rules, `padding-bottom:18px; border-bottom:1px solid var(--line)`:
    1. **Asking** — price + " CHF" at 17px
    2. **Listed** / **Auction ends** — `11h` or `5h`; rose if auction, peach if ≤6h, else `--ink`; sub-line "ago · scraped-time" or "bids still climbing"
    3. **Distance** — km + postcode/town sub-line
  - Below: Market value (`≈ 520 CHF`), Factor (`2.89x / bar 2.0x`, mint if clears else peach), Confidence (periwinkle bar + %). **No seller field here** — it's in the listing text.
  - **Model reasoning** — eyebrow, prose 13.5px/1.68 `--body` max 68ch, then `model · 1.2s` in `--dim`.
  - **Filters** (right column, ~1:1.45 split) — per-question ✓ mint / ✕ rose plus the question and the model's answer.
  - **Detected** — pills for components found (`· Accessory case`, mint, mint-tinted border) or missing (`✕ Original manual`, `--dim`).
  - **Listing text** — **full width**, below both columns. Eyebrow + hairline + "as scraped from tutti.ch". Card containing the raw German description at 13.5px/1.75, `white-space:pre-line` (paragraph breaks are meaningful). Footer meta: `Seller x · Listing id y · N views`. **No PLZ.**
- Action bar (`--rail`, top border): **Shortlist** (filled mint) · **Dismiss** (outline, rose on hover) · right-aligned shortcut legend `↵ open listing · S shortlist · D dismiss · J / K next`.

> Triage model: `Shortlist` and `Dismiss` replace the old single "Unpass" button. Dismiss maps to the existing unpass endpoint. Shortlist needs one new boolean column on the listing table.

### 2 · Hunts

Dense table, one row per hunt. Header `padding:20px 28px 16px` with bottom border: title, `4 configured · 3 enabled`, then **Describe a hunt** (outline, lilac on hover — opens the AI generator) and **New hunt** (filled mint).

Column header row is eyebrow-styled. Columns: On (44) · Hunt (flex) · Marketplaces (132) · New (46, right) · Relevant (62) · Passed (54) · Terms (60) · Factor (54) · Last run (82).

Row (`padding:14px 28px`, `border-bottom:1px solid var(--line-row)`, hover `background:var(--card)`):

- **Enabled toggle** — first column. This lives *here*, not in hunt settings: enabling/disabling is a list-level operation. Toggling off dims the hunt name to `--dim`, dims the diagnosis, and greys its rail dot.
- Hunt name 14.5px/600 + **one-line diagnosis** beneath in the diagnosis colour, e.g. `Terms working · thresholds tight · 148 near misses` (peach), `78% wrong product — laptops and prebuilts` (rose), `Balanced · listing rate doubled since June` (mint), `Paused 3 days ago` (dim).
- Marketplace pills in identity colours.
- New count 15px/700 mint when > 0, else `--dim`. Remaining metrics 13px `--sec`.

The diagnosis is the key idea: `analytics.js` already computes this verdict, but it was buried behind a tab and a dropdown. Promote it to the list.

### 2b · Hunt detail

Breadcrumb `Hunts / <name>`, title 25px/700, marketplace pills, `· running` / `· 12m ago`, **Run now** button. Three tabs, mint underline + weight 600 when active: **Health · Terms · Settings**.

Reading order on Health is deliberate — banner (what to do) → the chart that proves it → supporting evidence.

**Health**

1. **Diagnosis callout** — `background:rgba(var(--peach-rgb),0.09)`, `border:1px solid rgba(var(--peach-rgb),0.34)`, radius 10px. Headline 14px/700 peach, explanation 12.5px `--body`, and a **one-click fix button** (`Set factor to 1.8x`) in peach. Recolour by severity using the accent semantics.
2. **Grid `1.85fr 1fr`:**
   - **New listings per day** — the primary chart. 14 stacked bars, 156px tall, periwinkle total with a mint segment at the base for passed. Legend top-right. Day numbers beneath.
   - **Stats** as a compact vertical list (label / big value / delta), *not* a card row: New this week, Right product, Pass rate (mint), Near misses (peach), Median price.
3. **Grid `1.15fr 1fr`:** Funnel · 7 days (Scraped → Reached the model → Right product → Cleared thresholds → Notified; 18px bars ramping `--edge` → `--faint` → peri → mint) | Why listings were rejected (label, count, share, 4px bar; rose / peach / peri / lilac / faint).
4. **Grid `1fr 1fr`:** Marketplace yield (identity-coloured rows with 5px bars, rate, and `812 judged · 3s/q`) | **Value factor spread** — deliberately demoted to a 62px sparkline with `1.0x / 2.0x bar / 3.2x+` labels; below-bar bars `rgba(var(--peri-rgb),0.55)`, within-0.2x peach, cleared mint.

**Terms**

Header line `100 pooled · 41 proven (mint) · 12 untested · 8 retired`, then **Regenerate terms** (lilac hover) and **Add term**. Table: Term (flex) · Market (66, identity-coloured) · Queries (60) · Relevant (62) · Passed (54) · Expected yield (126px bar) · Score (56, 700, coloured by tier: mint → peri → lilac → peach → rose as yield falls). Rounded 10px container, header row on `--card`.

**Settings**

1. **Edit with AI** — card with `border:1px solid var(--edge-2)`. Lilac eyebrow, model select top-right, then a single pill input ("Also catch Elna and Husqvarna, ignore anything without a working confirmation, raise the ceiling to 400.") + filled lilac **Propose** button. Deliberately one line, not a big textarea — the fields below are the subject of the page. Proposing shows a diff for review before saving.
2. **Definition** — Name + Notify channel (password field, per-hunt webhook lives here, *not* in global settings); "What counts as the right product" textarea; "Valuation notes" textarea; **Filter questions** table where **each question has its own toggle** (off ⇒ row text and mode badge dim, question stops running but isn't deleted), a mode badge (`must pass` / `must fail` / `informational`), and a kill count (`142 killed`).
3. **Thresholds** — six sliders: Min value factor, Min absolute discount, Max asking price, Max distance, Min confidence, Max listing age to notify. Layout: 200px label · slider · 108px right-aligned value 14px/600.
4. **Marketplaces to scrape** — one toggle per marketplace with name in its identity colour (dim when off) and `38 terms · 3s per query` as a note. Nothing else here; term caps and sampler tuning moved to global settings.
5. **Sticky save bar** — pinned outside the scroll area, `--rail` + top border, shows `3 unsaved changes` in peach, then Delete hunt / Revert / **Save hunt** (filled mint). Only rendered on the Settings tab.

### 3 · Engine

Main column + `388px` live-log column (`--sunk`, left border).

- **Running card**: peach dot, `Running · <hunt>`, `4m 12s · 41 found · 7 new · 3 queued`, 63% in peach 20px/700. 5px progress bar with the mint→peri→peach gradient. Per-marketplace rows (identity colour, 4px bar, `7 / 20`, `~6m`). Footer: interval chips (15m/30m/1h/2h/4h, selected = mint) and `Next run in 52m 08s`.
- **Four stat cards**: Success rate (mint), Median duration (peach when degrading), New listings, Passed (mint).
- **Recent runs table**: When · Hunt · Status pill (`live` peach / `ok` mint / `failed` rose) · Took (peach if slow) · Found · New · Passed (600, mint when > 0).
- **Live log**: level filter pills (all / warn / error), then rows of `time (--faint) · LEVEL (600, coloured) · thread (--dim) · message (--body)`. INFO peri, WARN peach, ERROR rose, DEBUG dim.

Merging Schedule and Logs is intentional — the log is only ever read to understand what the engine just did.

### 4 · Settings

Single scrolling column, `max-width:820px`. **No subtabs** — there isn't enough config to justify them.

1. **Notifications** — default Discord webhook (password field, masked after save), Send test, enabled toggle. Note: "Per-hunt channels and thresholds live in each hunt."
2. **Provider & models** — API base URL, **API key** (password), **Refresh model list** button (periwinkle hover) + `218 models available · list pulled 2h ago`. Then one row per role — Evaluation / Search terms / Hunt generator — each a `<select>` populated from the fetched model list, with a per-1k cost on the right. No explanatory prose.
3. **Marketplaces** — global per-marketplace mechanics table: Market (identity colour) · Wait between · Timeout · Retries · Concurrency · Status (`healthy` mint / `rate-limited 2× today` peach). Caption about Ricardo's rate limit.
4. **Term scoring** — **placeholder card**, `border:1px dashed var(--edge-2)`, a `placeholder` badge and "moving here from per-hunt settings". Four sliders: Term pool cap per hunt, Retire below expected yield, Result depth per term, Untested term share per run. This block is not final — the sampler is still being built. Keep it visually marked as provisional.
5. **Location** — home postcode, with `Zürich · all distances measured from here`.
6. **Prompts** — one row per prompt with token count and edited-when, plus an Edit button opening the editor. (Absorbs the old Prompts tab.)
7. **Appearance** — Ink / Paper theme chips.
8. Save (filled mint) / Revert.

---

## Interactions & Behavior

- **Navigation** — rail switches screens; rail sub-items and hunt-table rows open a specific hunt's detail; breadcrumb returns to the list. Hunt detail tab state resets to Health on entry.
- **Deal selection** — clicking a queue row selects it; detail replaces. `J`/`K` move selection, `S` shortlists, `D` dismisses, `↵` opens the marketplace listing in a new tab. Shortlist/Dismiss should advance to the next deal automatically.
- **Listing links** — queue `↗` and the detail title both open the real listing (`https://www.<platform>.ch/<external_id>`) in a new tab. Use `target="_blank" rel="noopener"`.
- **Filters** — live, no Apply. Every change re-queries and updates the match count. Debounce slider input ~200ms. Persist filter state (localStorage or query params) so a reload keeps the view.
- **Toggles** — hunt enabled, filter question on/off, marketplace on/off. All optimistic with rollback on error.
- **Sticky save bar** — appears with an unsaved-change count once any hunt-settings field is dirty. Warn on navigation away while dirty.
- **Hover** — buttons shift `border-color` and `color` to their semantic accent; table and list rows shift to `--card`. No transforms, no shadow changes.
- **Live updates** — the running card, rail scrape card, live log, and deal queue should update while a scrape runs (poll or SSE, whichever the backend already does). New deals arriving in the queue should not steal the current selection.
- **Theme** — sets `data-theme` on the root; persist to config (the existing app already treats `config.yaml` as source of truth with localStorage as a pre-paint cache — keep that).

### States not yet designed

Empty (first run, no hunts, no deals), loading skeletons, error/offline, and the New hunt / Describe-a-hunt creation flow. Ask before inventing these.

### Responsive

Designed for 1440×900 desktop only. Intent when narrower:

- Below ~1200px: collapse the Engine log column into a tab, and the Deals detail into a full-width view with a back button (queue becomes a separate view).
- Below ~900px: rail collapses to icons or a drawer.
- Hit targets on touch must reach 44px — current controls are ~19–34px and are mouse-targeted.

---

## State Management

Global: `screen`, `theme`, live engine status (running hunt, progress, per-marketplace state, log buffer), hunt list with metrics + diagnosis.

Deals: `selectedDealId`, `filters` (hunts[], marketplaces[], verdicts[], listedWithinHours, maxDistanceKm, priceMin, priceMax, minFactor, auctionEndsWithinHours, sort), `matchCount`, paging cursor.

Hunt detail: `huntId`, `activeTab`, dirty form model (definition text fields, filter questions with enabled flags, thresholds, marketplace flags), `isDirty` + change count.

Settings: provider config, fetched model list + fetched-at, per-marketplace mechanics, prompt list, theme.

Everything reads from the existing FastAPI routers — inspect `src/dealcourier/web/routers/` for current shapes. New backend surface the design implies: a shortlist flag on listings, per-day scraped/passed aggregation per hunt, rejection-reason aggregation, a provider model-list endpoint, and per-marketplace request-pacing config.

---

## Assets

None. No icons, no images, no logos. Every glyph is a Unicode character (`↗ ↑ ↓ ✓ ✕ ·`). Only external dependency is the Plus Jakarta Sans webfont. Listing thumbnails come from the scraper at runtime; the prototype uses `repeating-linear-gradient` hatch placeholders.

---

## Files

| File | What it is |
|---|---|
| `DealCourier Redesign v2.dc.html` | The design reference. All five screens, both themes, working nav / tabs / filters / toggles / theme switch. |
| `support.js` | Runtime needed to open the reference in a browser. Not part of the deliverable. |

To view: put both files in the same folder and open the `.dc.html` in a browser. The prototype's own tweak controls let you jump straight to any screen and flip the theme; you can also edit the `startScreen` / `theme` defaults in the `data-props` JSON at the bottom of the file.

Reference implementation to replace, in the DealCourier repo: `src/dealcourier/web/frontend/` (templates, `static/css/app.css`, `static/css/themes.css`, `static/js/*.js`).
