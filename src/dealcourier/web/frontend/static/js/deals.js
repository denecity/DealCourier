// Deals: a triage inbox. Queue on the left, one deal on the right.
//
// Filtering is live with no Apply button, and the panel expands in flow rather
// than as an overlay -- you have to be able to watch the match count change
// while dragging a slider, which an overlay covering the queue prevents.

const DEAL_FILTER_KEY = 'dc-deal-filters';

const DEFAULT_FILTERS = {
    hunts: [], marketplaces: [], verdicts: ['passed'],
    q: '',
    listedWithinHours: 12,
    maxDistanceKm: 45,
    priceMin: 0, priceMax: 600,
    minFactor: 1.4,
    auctionEndsWithinHours: null,
    sort: 'scraped_at',
};

let filters = loadFilters();
let deals = [];
let selectedDeal = null;
let filtersOpen = false;
// The unfiltered count, so an empty queue can say what it is hiding.
let totalUnfiltered = 0;
let searchTimer = null;

function loadFilters() {
    // localStorage is the first paint only -- it is synchronous, so the queue
    // renders with your filters instead of flashing the defaults. The server
    // is the source of truth; syncFilters() reconciles a moment later.
    // Merged over the defaults so a filter added later isn't undefined.
    try {
        return { ...DEFAULT_FILTERS, ...JSON.parse(localStorage.getItem(DEAL_FILTER_KEY) || '{}') };
    } catch (e) {
        return { ...DEFAULT_FILTERS };
    }
}

// The dashboard is reached from two origins -- the LAN address and the public
// hostname -- and localStorage does not cross that boundary. Filters set on the
// desktop have to be there on the phone, so they live on the server.
async function syncFilters() {
    try {
        const data = await (await fetch(API + '/api/deal-filters')).json();
        if (!data.filters) return;              // never saved; keep the defaults
        filters = { ...DEFAULT_FILTERS, ...data.filters };
        try { localStorage.setItem(DEAL_FILTER_KEY, JSON.stringify(filters)); } catch (e) {}
    } catch (e) { /* offline or starting up: the cached copy stands */ }
}

let filterSaveTimer = null;

function saveFilters() {
    try { localStorage.setItem(DEAL_FILTER_KEY, JSON.stringify(filters)); } catch (e) {}
    // Debounced: dragging a slider commits on every release, and each one is a
    // config write. The local copy is already current, so a late write costs
    // nothing.
    clearTimeout(filterSaveTimer);
    const snapshot = { ...filters };
    filterSaveTimer = setTimeout(() => {
        fetch(API + '/api/deal-filters', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filters: snapshot }),
        }).catch(() => {});
    }, 500);
}

function activeFilterCount() {
    let n = filters.hunts.length + filters.marketplaces.length;
    if (filters.verdicts.length && filters.verdicts.join() !== 'passed') n++;
    for (const [key, value] of Object.entries(DEFAULT_FILTERS)) {
        if (['hunts', 'marketplaces', 'verdicts', 'q', 'sort'].includes(key)) continue;
        if (filters[key] !== value) n++;
    }
    return n;
}

// ─── Loading ───────────────────────────────────────────────

function dealQuery() {
    const p = new URLSearchParams();
    filters.hunts.forEach(id => p.append('search_item_id', id));
    filters.marketplaces.forEach(m => p.append('platform', m));
    filters.verdicts.forEach(v => p.append('verdict', v));
    if (filters.q) p.set('q', filters.q);
    if (filters.priceMin) p.set('min_price', filters.priceMin);
    if (filters.priceMax) p.set('max_price', filters.priceMax);
    if (filters.minFactor) p.set('min_value_factor', filters.minFactor);
    if (filters.maxDistanceKm) p.set('max_distance_km', filters.maxDistanceKm);
    if (filters.listedWithinHours) p.set('listed_within_hours', filters.listedWithinHours);
    if (filters.auctionEndsWithinHours) p.set('max_auction_hours', filters.auctionEndsWithinHours);
    p.set('sort', filters.sort);
    p.set('per_page', '100');
    // Homes have their own screen, filters and sense of "a good deal".
    p.set('kind', 'goods');
    return p.toString();
}

async function loadDeals(keepSelection = true) {
    const previous = selectedDeal && selectedDeal.id;
    const data = await (await fetch(API + '/api/listings?' + dealQuery())).json();
    if (!totalUnfiltered) {
        // Fetched once, only to make the empty state honest about scale.
        const all = await (await fetch(API + '/api/listings?per_page=1&kind=goods')).json();
        totalUnfiltered = all.total || 0;
    }
    deals = data.listings || [];

    document.getElementById('deal-count').textContent =
        deals.length + (data.total > deals.length ? ' of ' + data.total : '') + ' matching';
    const matches = document.getElementById('match-count');
    if (matches) matches.textContent = data.total + ' matching';

    // New deals arriving must never steal the selection out from under you.
    const keep = keepSelection && previous && deals.find(d => d.id === previous);
    selectedDeal = keep || deals[0] || null;

    renderQueue();
    renderDetail();
    document.getElementById('nav-deals').textContent = data.total || '';
}

// ─── Queue ─────────────────────────────────────────────────

function ageLabel(d) {
    if (d.auction_end_at) {
        const hours = hoursBetween(new Date().toISOString(), d.auction_end_at);
        if (hours != null && hours > 0) {
            return { text: 'ends in ' + formatDuration(hours), cls: 'soon' };
        }
    }
    const age = hoursBetween(d.listed_at || d.scraped_at, new Date().toISOString());
    if (age == null) return { text: '', cls: '' };
    // Under six hours is the window where being first actually matters.
    return { text: formatDuration(age) + ' ago', cls: age <= 6 ? 'fresh' : '' };
}

function factorPill(d) {
    if (d.value_factor == null) return '';
    const bar = huntBar(d.search_item_id);
    const clears = bar == null || d.value_factor >= bar;
    return '<span class="pill' + (clears ? ' good' : '') + '">'
        + d.value_factor.toFixed(1) + 'x</span>';
}

function huntBar(huntId) {
    const hunt = huntsCache.find(h => h.id === huntId);
    return hunt ? hunt.min_value_factor : null;
}

function huntName(huntId) {
    const hunt = huntsCache.find(h => h.id === huntId);
    return hunt ? hunt.name : '—';
}

function renderQueue() {
    const el = document.getElementById('deal-list');
    if (!deals.length) {
        // Never a dead end. The shipped defaults are deliberately tight, so an
        // empty queue is the expected first sight on a hunt that has only just
        // started collecting -- it has to say what to do about that rather than
        // looking like nothing works.
        el.innerHTML = '<div class="empty">'
            + '<p>Nothing matches these filters.</p>'
            + (totalUnfiltered
                ? '<p class="muted">' + totalUnfiltered + ' deals exist in total.</p>'
                : '')
            + '<button class="btn sm" onclick="resetFilters()" '
            + 'style="margin-top:12px">Reset filters</button></div>';
        return;
    }

    el.innerHTML = deals.map(d => {
        const age = ageLabel(d);
        const url = safeUrl(d.url);
        return '<div class="deal' + (selectedDeal && d.id === selectedDeal.id ? ' on' : '')
            + '" onclick="selectDeal(' + d.id + ')">'
            + (d.image_url
                ? '<img class="thumb" loading="lazy" decoding="async" alt="" src="'
                  + esc(safeUrl(d.image_url)) + '">'
                : '<div class="thumb"></div>')
            + '<div class="d-body">'
            + '<div class="d-line">'
            + '<span class="d-title">' + esc(d.title) + '</span>'
            + (url ? '<a class="d-out" href="' + esc(url) + '" target="_blank" rel="noopener"'
                   + ' onclick="event.stopPropagation()" title="Open on the marketplace">↗</a>' : '')
            + '<span class="d-price">' + d.price + '<small> CHF</small></span>'
            + '</div>'
            + '<div class="d-meta">'
            + '<span class="d-age ' + age.cls + '">' + esc(age.text) + '</span>'
            + (d.distance_km != null ? '<span class="muted">' + Math.round(d.distance_km) + ' km</span>' : '')
            + '<span class="m-' + esc(d.platform) + '">' + esc(d.platform) + '</span>'
            + '<span class="d-factor">' + factorPill(d) + '</span>'
            + '</div>'
            + '<div class="d-sub">' + esc(huntName(d.search_item_id))
            + (d.estimated_value ? ' · market ≈ ' + d.estimated_value + ' CHF' : '')
            + '</div></div></div>';
    }).join('');
}

function selectDeal(id) {
    selectedDeal = deals.find(d => d.id === id) || null;
    document.getElementById('app').classList.add('detail-open');
    renderQueue();
    renderDetail();
}

// ─── Detail ────────────────────────────────────────────────

// The scrapers capture exactly one image per listing -- the marketplace's own
// list thumbnail. There is no gallery to build and no full-size version to fall
// back from, so the thumbnail IS the photo here. Better upscaled than absent:
// with no image at all the detail reads as a broken page rather than a listing.
function photoColumn(d) {
    const src = d.image_url ? safeUrl(d.image_url) : '';
    return '<div class="photo">'
        + (src
            // A thumbnail 404s once a listing is taken down, and a broken-image
            // icon is worse than the placeholder it replaces.
            ? '<img class="photo-main" src="' + esc(src) + '" alt="" decoding="async"'
              + ' onerror="this.className=\'photo-main blank\';this.removeAttribute(\'src\')">'
            : '<div class="photo-main blank"></div>')
        + '<div class="photo-note">'
        + (src ? 'Marketplace thumbnail · open the listing for full-size photos'
               : 'No image scraped')
        + '</div></div>';
}

function renderDetail() {
    const el = document.getElementById('deal-detail');
    const d = selectedDeal;
    if (!d) {
        el.innerHTML = '<div class="empty">Select a deal.</div>';
        return;
    }

    const index = deals.findIndex(x => x.id === d.id);
    const url = safeUrl(d.url);
    const age = ageLabel(d);
    const bar = huntBar(d.search_item_id);
    const clears = d.value_factor != null && (bar == null || d.value_factor >= bar);

    const filterRows = Object.entries(d.filter_results || {}).map(([, r]) => {
        const ok = r && r.passed;
        return '<div class="qa"><span class="mark ' + (ok ? 'y">✓' : 'n">✕') + '</span>'
            + '<span>' + esc((r && r.reason) || '') + '</span></div>';
    }).join('') || '<p class="muted">No filter questions on this hunt.</p>';

    const detected = (d.components || []).map(c =>
        '<span class="pill good">· ' + esc(c) + '</span>').join('')
        || '<span class="muted">Nothing itemised.</span>';

    el.innerHTML =
        '<div class="detail-head">'
        + '<span class="pill m-' + esc(d.platform) + '">' + esc(d.platform) + '</span>'
        + '<span>' + esc(huntName(d.search_item_id)) + '</span>'
        + '<span class="muted">· seen ' + esc(relativeTime(d.scraped_at)) + '</span>'
        + '<span class="pos">' + (index + 1) + ' / ' + deals.length + '</span>'
        + '<button class="round-btn" onclick="step(-1)" aria-label="Previous deal">↑</button>'
        + '<button class="round-btn" onclick="step(1)" aria-label="Next deal">↓</button>'
        + '</div>'

        + '<div class="detail-body">'
        + '<div class="detail-top">'
        + photoColumn(d)
        + '<div class="detail-text">'
        + (url ? '<a class="dt-title" href="' + esc(url) + '" target="_blank" rel="noopener">'
               + esc(d.title) + '<span style="font-size:15px">↗</span></a>'
              : '<div class="dt-title">' + esc(d.title) + '</div>')

        + '<div class="hero">'
        + '<div><div class="eyebrow">Asking</div><div class="v">' + d.price
        + '<small> CHF</small></div></div>'
        + '<div><div class="eyebrow">' + (d.auction_end_at ? 'Auction ends' : 'Listed') + '</div>'
        + '<div class="v ' + age.cls + '">' + esc(age.text.replace(' ago', '').replace('ends in ', '')) + '</div>'
        + '<div class="s">' + (d.auction_end_at ? 'bids still climbing' : 'ago') + '</div></div>'
        + '<div><div class="eyebrow">Distance</div><div class="v">'
        + (d.distance_km != null ? Math.round(d.distance_km) + '<small> km</small>' : '—')
        + '</div><div class="s">' + esc(d.location || d.postcode || '') + '</div></div>'
        + '</div>'

        + '<div class="metrics">'
        + '<div><div class="eyebrow">Market value</div><div>'
        + (d.estimated_value ? '≈ ' + d.estimated_value + ' CHF' : '—') + '</div></div>'
        + '<div><div class="eyebrow">Factor</div><div class="' + (clears ? 'm-tutti' : '') + '">'
        + (d.value_factor != null ? d.value_factor.toFixed(2) + 'x' : '—')
        + (bar ? ' <span class="muted">/ bar ' + bar + 'x</span>' : '') + '</div></div>'
        + '<div><div class="eyebrow">Confidence</div>'
        + '<div class="bar"><i style="width:' + Math.round((d.confidence || 0) * 100) + '%"></i></div>'
        + '<div class="s muted">' + Math.round((d.confidence || 0) * 100) + '%</div></div>'
        + '</div>'

        + '<div class="two-col">'
        + '<div><div class="eyebrow">Model reasoning</div>'
        + '<p class="prose">' + esc(d.eval_reasoning || 'Not evaluated.') + '</p>'
        + '<div class="eyebrow" style="margin-top:18px">Detected</div>'
        + '<div class="detected" style="margin-top:7px">' + detected + '</div></div>'
        + '<div><div class="eyebrow">Filters</div>'
        + '<div style="margin-top:8px">' + filterRows + '</div></div>'
        + '</div>'

        + '</div></div>'
        + '<div class="listing-text">'
        + '<div class="eyebrow">Listing text · as scraped from ' + esc(d.platform) + '</div>'
        + '<div class="card"><pre>' + esc(d.description || '(no description)') + '</pre></div>'
        + (d.seller_name
            ? '<div class="s muted" style="margin-top:7px">Seller ' + esc(d.seller_name)
              + ' · Listing id ' + esc(d.platform_id) + '</div>' : '')
        + '</div>'
        + '</div>'

        + '<div class="actions">'
        + shortlistButton(d, 'triage')
        + '<button class="btn danger" onclick="triage(' + d.id + ', \'dismiss\')">Dismiss</button>'
        + unpassButton(d, 'triage')
        + '<span class="keys">↵ open listing · S shortlist · D dismiss · U unpass · J / K next</span>'
        + '</div>';
}

function step(delta) {
    if (!deals.length) return;
    const index = deals.findIndex(d => selectedDeal && d.id === selectedDeal.id);
    const next = deals[Math.min(Math.max(index + delta, 0), deals.length - 1)];
    if (next) selectDeal(next.id);
}

// Triaging is a stream: shortlisting, dismissing and unpassing move on to the
// next deal. A deal only leaves the queue when it no longer matches the active
// verdict chips -- shortlisting under "Passed" keeps it, unshortlisting under
// "Shortlisted" drops it. Undo actions stay on the deal you are looking at.
async function triage(id, action) {
    const [kept, select] = await runTriage(deals, id, action, filters.verdicts);
    deals = kept;
    selectedDeal = deals.find(d => d.id === select) || null;
    renderQueue();
    renderDetail();
    document.getElementById('deal-count').textContent = deals.length + ' matching';
}

// ─── Filters ───────────────────────────────────────────────

function toggleFilters() {
    filtersOpen = !filtersOpen;
    const panel = document.getElementById('deal-filters');
    panel.hidden = !filtersOpen;
    document.getElementById('filter-btn').setAttribute('aria-expanded', String(filtersOpen));
    if (filtersOpen) renderFilters();
}

function chipGroup(label, options, selected, handler) {
    return '<div class="fgroup"><div class="eyebrow">' + esc(label) + '</div>'
        + '<div class="fchips">' + options.map(o =>
            '<button class="chip' + (selected.includes(o.value) ? ' on' : '') + '"'
            + ' onclick="' + handler + '(' + JSON.stringify(o.value).replace(/"/g, '&quot;') + ')">'
            + esc(o.label) + '</button>').join('')
        + '</div></div>';
}

// Every range control's formatter, keyed so a live drag can update the label
// without re-rendering the panel. Rebuilding the DOM on `input` destroys the
// element the pointer is captured by, so the thumb stops following the mouse
// after a few pixels -- which made every slider unusable.
const RANGE_FORMAT = {};

function rangeRow(label, key, min, max, step, ticks, format, colour) {
    const value = filters[key];
    RANGE_FORMAT[key] = { format, colour, max };
    const shown = value == null ? 'any' : format(value);
    return '<div class="frange">'
        + '<div class="frange-top"><span class="eyebrow">' + esc(label) + '</span>'
        + '<b id="fv-' + key + '" style="color:'
        + (value == null ? 'var(--dim)' : (colour || 'var(--ink)')) + '">'
        + esc(shown) + '</b></div>'
        + '<input type="range" min="' + min + '" max="' + max + '" step="' + step + '"'
        + ' value="' + (value == null ? max : value) + '"'
        + ' oninput="dragRange(\'' + key + '\', this.value)"'
        + ' onchange="commitRange(\'' + key + '\', this.value)">'
        + '<div class="fticks">' + ticks.map(t => '<span>' + esc(t) + '</span>').join('') + '</div>'
        + '</div>';
}

function renderFilters() {
    const el = document.getElementById('deal-filters');
    el.className = 'filters';
    el.innerHTML =
        chipGroup('Hunt', huntsCache.filter(h => h.kind !== 'property')
                                   .map(h => ({ label: h.name, value: h.id })),
                  filters.hunts, 'toggleHunt')
        + chipGroup('Marketplace',
                    ['tutti', 'ricardo', 'anibis'].map(m => ({ label: m, value: m })),
                    filters.marketplaces, 'toggleMarket')
        + chipGroup('Verdict', [
            { label: 'Passed', value: 'passed' },
            { label: 'Near miss', value: 'near_miss' },
            { label: 'Right product', value: 'relevant' },
            { label: 'Wrong product', value: 'irrelevant' },
            { label: 'Shortlisted', value: 'shortlisted' },
            { label: 'Unpassed', value: 'unpassed' },
            { label: 'Dismissed', value: 'dismissed' },
        ], filters.verdicts, 'toggleVerdict')

        + '<div class="fdiv"></div>'
        + rangeRow('Listed within', 'listedWithinHours', 1, 168, 1,
                   ['1h', '3d', '7d'], v => v >= 24 ? Math.round(v / 24) + ' days' : v + ' hours',
                   'var(--peach)')
        + rangeRow('Distance', 'maxDistanceKm', 5, 200, 5, ['5 km', '100', '200 km'],
                   v => v + ' km')
        + rangeRow('Max asking price', 'priceMax', 0, 2000, 50, ['0', '1000', '2000 CHF'],
                   v => v + ' CHF')
        // 0 to 10, not 1 to 4. On real data 91% of value factors are BELOW
        // 1.0 -- a floor of 1.0x hides almost everything, and the ceiling has
        // to leave room to isolate the rare 5x+ finds. 0 means no filter.
        + rangeRow('Min value factor', 'minFactor', 0, 10, 0.1,
                   ['any', '2x', '5x', '10x'],
                   v => Number(v) ? Number(v).toFixed(1) + 'x' : 'any')
        + rangeRow('Auction ends within', 'auctionEndsWithinHours', 1, 168, 1,
                   ['1h', '3d', 'any'], v => v + ' hours')

        + '<div class="fdiv"></div>'
        + '<div class="ffoot">'
        + '<select style="width:auto" onchange="setSort(this.value)">'
        + [['scraped_at', 'Newest first'], ['price', 'Lowest price'],
           ['value_factor', 'Highest factor'], ['distance_km', 'Nearest']]
            .map(([v, l]) => '<option value="' + v + '"'
                + (filters.sort === v ? ' selected' : '') + '>' + l + '</option>').join('')
        + '</select>'
        + '<span class="matches" id="match-count"></span>'
        + '<button class="btn sm tertiary" onclick="resetFilters()">Reset</button>'
        + '</div>';
    document.getElementById('filter-count').textContent =
        activeFilterCount() ? '(' + activeFilterCount() + ')' : '';
}

function toggleIn(list, value) {
    const i = list.indexOf(value);
    if (i >= 0) list.splice(i, 1); else list.push(value);
}

function applyFilters() {
    saveFilters();
    renderFilters();
    loadDeals(false);
}

function toggleHunt(id) { toggleIn(filters.hunts, id); applyFilters(); }
function toggleMarket(m) { toggleIn(filters.marketplaces, m); applyFilters(); }
function toggleVerdict(v) { toggleIn(filters.verdicts, v); applyFilters(); }
function setSort(v) { filters.sort = v; applyFilters(); }

// While the pointer is down: update only the number beside the label, and
// query on a debounce. Nothing is re-rendered, so the thumb keeps tracking.
function dragRange(key, value) {
    const spec = RANGE_FORMAT[key] || {};
    const numeric = rangeValue(key, value, spec.max);
    filters[key] = numeric;

    const readout = document.getElementById('fv-' + key);
    if (readout) {
        readout.textContent = numeric == null ? 'any' : spec.format(numeric);
        readout.style.color = numeric == null ? 'var(--dim)' : (spec.colour || 'var(--ink)');
    }

    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadDeals(false), 200);
}

// On release: persist and re-render, which is safe now that the drag is over.
function commitRange(key, value) {
    const spec = RANGE_FORMAT[key] || {};
    filters[key] = rangeValue(key, value, spec.max);
    saveFilters();
    renderFilters();
    loadDeals(false);
}

function rangeValue(key, value, max) {
    const numeric = Number(value);
    // The top of the track means "no limit" on the open-ended controls.
    const openEnded = key === 'auctionEndsWithinHours' || key === 'listedWithinHours';
    return (openEnded && max != null && numeric >= max) ? null : numeric;
}

function resetFilters() {
    filters = { ...DEFAULT_FILTERS };
    applyFilters();
}

// ─── Keyboard ──────────────────────────────────────────────

document.addEventListener('keydown', e => {
    if (currentScreen !== 'deals' || !selectedDeal) return;
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
    if (typing || e.metaKey || e.ctrlKey || e.altKey) return;

    if (e.key === 'j' || e.key === 'J') { e.preventDefault(); step(1); }
    else if (e.key === 'k' || e.key === 'K') { e.preventDefault(); step(-1); }
    else if (e.key === 's' || e.key === 'S') { e.preventDefault(); triage(selectedDeal.id, toggleShortlistAction(selectedDeal)); }
    else if (e.key === 'd' || e.key === 'D') { e.preventDefault(); triage(selectedDeal.id, 'dismiss'); }
    else if ((e.key === 'u' || e.key === 'U') && (selectedDeal.passed_filters || selectedDeal.unpassed)) {
        e.preventDefault();
        triage(selectedDeal.id, selectedDeal.unpassed ? 'repass' : 'unpass');
    }
    else if (e.key === 'Enter') {
        const url = safeUrl(selectedDeal.url);
        if (url) window.open(url, '_blank', 'noopener');
    }
});
