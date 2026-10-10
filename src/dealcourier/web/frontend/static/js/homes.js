// Homes: property listings as a list or a map, one home in detail on the right.
//
// Same triage shape as Deals -- queue left, detail right, J/K/S/D -- because
// the job is the same. What differs is what you judge a flat by: where it is
// (commute, noise, transit), what it costs per m² against its neighbours, and
// what the photos show. All three come precomputed from the evaluator; this
// screen only lays them out.

const HOME_FILTER_KEY = 'dc-home-filters';

const DEFAULT_HOME_FILTERS = {
    hunts: [], sources: [], verdicts: ['passed'], q: '',
    maxPrice: null, minRooms: null, minArea: null,
    maxCommute: null, maxNoise: null, minScore: null,
    listedWithinHours: null, sort: 'scraped_at',
};

const HOME_SOURCES = ['flatfox', 'realadvisor', 'tutti', 'comparis', 'homegate', 'immoscout24'];

let homeFilters = loadHomeFilters();
let homes = [];
let homeTotal = 0;
let selectedHomeId = null;
let homeDetail = null;
let homeDetailCache = {};
let homeView = 'list';
let homeFiltersOpen = false;
let homeImageIndex = 0;
let homeSearchTimer = null;

function loadHomeFilters() {
    try {
        return { ...DEFAULT_HOME_FILTERS, ...JSON.parse(localStorage.getItem(HOME_FILTER_KEY) || '{}') };
    } catch (e) {
        return { ...DEFAULT_HOME_FILTERS };
    }
}

async function syncHomeFilters() {
    try {
        const data = await (await fetch(API + '/api/home-filters')).json();
        if (!data.filters) return;
        homeFilters = { ...DEFAULT_HOME_FILTERS, ...data.filters };
        try { localStorage.setItem(HOME_FILTER_KEY, JSON.stringify(homeFilters)); } catch (e) {}
    } catch (e) { /* the cached copy stands */ }
}

let homeFilterSaveTimer = null;

function saveHomeFilters() {
    try { localStorage.setItem(HOME_FILTER_KEY, JSON.stringify(homeFilters)); } catch (e) {}
    clearTimeout(homeFilterSaveTimer);
    const snapshot = { ...homeFilters };
    homeFilterSaveTimer = setTimeout(() => {
        fetch(API + '/api/home-filters', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ filters: snapshot }),
        }).catch(() => {});
    }, 500);
}

function propertyHunts() {
    return huntsCache.filter(h => h.kind === 'property');
}

// ─── Formatting ────────────────────────────────────────────

function chf(n) {
    if (n == null) return '—';
    return Math.round(n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, "'");
}

function rentUnit(d) {
    const details = d.property_details || {};
    return details.offer_type === 'buy' ? ' CHF' : ' CHF/mo';
}

function scoreClass(score) {
    if (score == null) return '';
    return score >= 70 ? 'good' : score >= 50 ? 'warn' : 'bad';
}

// CSS tokens, read at use time so a theme switch recolours the map too.
function token(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

function homeScoreColour(p) {
    if (!p.evaluated || p.score == null) return token('--faint');
    return p.score >= 70 ? token('--mint') : p.score >= 50 ? token('--peach') : token('--rose');
}

// ─── Loading ───────────────────────────────────────────────

function homeQuery() {
    const p = new URLSearchParams();
    homeFilters.hunts.forEach(id => p.append('search_item_id', id));
    homeFilters.sources.forEach(m => p.append('platform', m));
    homeFilters.verdicts.forEach(v => p.append('verdict', v));
    if (homeFilters.q) p.set('q', homeFilters.q);
    const pairs = [['maxPrice', 'max_price'], ['minRooms', 'min_rooms'], ['minArea', 'min_area'],
                   ['maxCommute', 'max_commute'], ['maxNoise', 'max_noise'],
                   ['minScore', 'min_score'], ['listedWithinHours', 'listed_within_hours']];
    pairs.forEach(([key, param]) => {
        if (homeFilters[key] != null && homeFilters[key] !== '') p.set(param, homeFilters[key]);
    });
    return p;
}

async function loadHomes(keepSelection = true) {
    const p = homeQuery();
    p.set('sort', homeFilters.sort);
    p.set('per_page', '200');
    let data;
    try {
        data = await (await fetch(API + '/api/properties?' + p.toString())).json();
    } catch (e) {
        data = { listings: [], total: 0 };
    }
    homes = data.listings || [];
    homeTotal = data.total || 0;
    document.getElementById('home-count').textContent =
        homes.length + (homeTotal > homes.length ? ' of ' + homeTotal : '') + ' matching';
    document.getElementById('nav-homes').textContent = homeTotal || '';

    const keep = keepSelection && selectedHomeId && homes.find(h => h.id === selectedHomeId);
    if (!keep) selectedHomeId = homes.length ? homes[0].id : null;

    if (homeView === 'map') renderHomeMap();
    else renderHomeList();
    await loadHomeDetail();
}

async function loadHomeDetail() {
    if (!selectedHomeId) {
        homeDetail = null;
        return renderHomeDetail();
    }
    const id = selectedHomeId;
    if (!homeDetailCache[id]) {
        try {
            homeDetailCache[id] = await (await fetch(API + '/api/properties/' + id)).json();
        } catch (e) {
            homeDetailCache[id] = null;
        }
    }
    // A slow response for a listing you already moved past must not win.
    if (id !== selectedHomeId) return;
    homeDetail = homeDetailCache[id];
    homeImageIndex = 0;
    renderHomeDetail();
}

function selectHome(id) {
    selectedHomeId = id;
    document.getElementById('app').classList.add('detail-open');
    if (homeView === 'list') renderHomeList();
    else highlightMarker();
    loadHomeDetail();
}

// ─── Screen shell ──────────────────────────────────────────

function renderHomesScreen() {
    const root = document.getElementById('screen-homes');
    root.classList.toggle('map-mode', homeView === 'map');
    document.getElementById('home-view-list').classList.toggle('on', homeView === 'list');
    document.getElementById('home-view-map').classList.toggle('on', homeView === 'map');
    document.getElementById('home-list').hidden = homeView !== 'list';
    document.getElementById('home-map-wrap').hidden = homeView !== 'map';
    document.getElementById('home-search').value = homeFilters.q || '';
    document.getElementById('home-filter-count').textContent =
        activeHomeFilterCount() ? '(' + activeHomeFilterCount() + ')' : '';
}

function setHomeView(view) {
    homeView = view;
    try { localStorage.setItem('dc-home-view', view); } catch (e) {}
    renderHomesScreen();
    if (view === 'map') {
        ensureHomeMap();
        renderHomeMap();
    } else {
        renderHomeList();
    }
}

async function enterHomes() {
    try { homeView = localStorage.getItem('dc-home-view') || 'list'; } catch (e) {}
    renderHomesScreen();
    if (homeView === 'map') ensureHomeMap();
    await loadHomes();
}

// ─── List ──────────────────────────────────────────────────

function homeRow(d) {
    const url = safeUrl(d.url);
    const commute = d.best_commute;
    const sub = [
        [d.postcode, d.location].filter(Boolean).join(' '),
        commute ? esc(commute.label) + ' ' + commute.minutes + ' min' : '',
        d.road_noise_db != null ? Math.round(d.road_noise_db) + ' dB' : '',
        d.oev_class ? 'ÖV ' + d.oev_class : '',
    ].filter(Boolean).join(' · ');
    const age = ageLabel(d);
    return '<div class="deal home' + (d.id === selectedHomeId ? ' on' : '') + '"'
        + ' onclick="selectHome(' + d.id + ')">'
        + (d.image_url
            ? '<img class="thumb wide" loading="lazy" decoding="async" alt="" src="' + safeUrl(d.image_url) + '"'
              + ' onerror="this.removeAttribute(\'src\')">'
            : '<div class="thumb wide"></div>')
        + '<div class="d-body">'
        + '<div class="d-line"><span class="d-title">' + esc(d.title) + '</span>'
        + (url ? '<a class="d-out" href="' + url + '" target="_blank" rel="noopener"'
               + ' onclick="event.stopPropagation()" title="Open the listing">↗</a>' : '')
        + '<span class="d-price">' + chf(d.price) + '<small>' + rentUnit(d) + '</small></span></div>'
        + '<div class="d-meta">'
        + '<span class="d-age ' + age.cls + '">' + esc(age.text) + '</span>'
        + (d.rooms ? '<span>' + d.rooms + ' rm</span>' : '')
        + (d.living_area_m2 ? '<span>' + Math.round(d.living_area_m2) + ' m²</span>' : '')
        + (d.price_per_m2 ? '<span class="muted">' + d.price_per_m2 + '/m²</span>' : '')
        + '<span class="m-' + esc(d.platform) + '">' + esc(d.platform) + '</span>'
        + '<span class="d-factor">'
        + (d.score != null ? '<span class="pill score ' + scoreClass(d.score) + '">' + Math.round(d.score) + '</span>'
            : d.evaluated ? '' : '<span class="pill">pending</span>')
        + '</span></div>'
        + '<div class="d-sub">' + sub + '</div>'
        + '</div></div>';
}

function renderHomeList() {
    const el = document.getElementById('home-list');
    if (!homes.length) {
        el.innerHTML = '<div class="empty"><p>No homes match these filters.</p>'
            + (propertyHunts().length ? ''
                : '<p class="muted">Create a home hunt first: Hunts → New hunt → Home.</p>')
            + '<button class="btn sm" onclick="resetHomeFilters()" style="margin-top:12px">'
            + 'Reset filters</button></div>';
        return;
    }
    el.innerHTML = homes.map(homeRow).join('');
}

// ─── Detail ────────────────────────────────────────────────

function gallery(d) {
    const urls = (d.image_urls && d.image_urls.length) ? d.image_urls : (d.image_url ? [d.image_url] : []);
    if (!urls.length) return '<div class="gallery"><div class="g-main blank"></div></div>';
    const i = Math.min(homeImageIndex, urls.length - 1);
    return '<div class="gallery">'
        + '<div class="g-stage">'
        + '<img class="g-main" alt="Photo ' + (i + 1) + ' of ' + urls.length + '" src="' + safeUrl(urls[i]) + '"'
        + ' onerror="this.classList.add(\'blank\');this.removeAttribute(\'src\')">'
        + (urls.length > 1
            ? '<button class="g-nav prev" onclick="stepPhoto(-1)" aria-label="Previous photo">‹</button>'
              + '<button class="g-nav next" onclick="stepPhoto(1)" aria-label="Next photo">›</button>'
            : '')
        + '<span class="g-count">' + (i + 1) + ' / ' + urls.length + '</span>'
        + '</div>'
        + (urls.length > 1 ? '<div class="g-strip">' + urls.slice(0, 24).map((u, n) =>
            '<img loading="lazy" alt="" class="' + (n === i ? 'on' : '') + '" src="' + safeUrl(u) + '"'
            + ' onclick="showPhoto(' + n + ')" onerror="this.remove()">').join('') + '</div>' : '')
        + '</div>';
}

function stepPhoto(delta) {
    const urls = (homeDetail && homeDetail.image_urls) || [];
    if (!urls.length) return;
    homeImageIndex = (homeImageIndex + delta + urls.length) % urls.length;
    repaintGallery();
}

function showPhoto(n) { homeImageIndex = n; repaintGallery(); }

// Only the gallery is repainted: rebuilding the whole detail would also
// rebuild its mini-map and reset the scroll.
function repaintGallery() {
    const host = document.getElementById('home-gallery');
    if (host && homeDetail) host.innerHTML = gallery(homeDetail);
}

function stat(label, value, sub, cls) {
    return '<div><div class="eyebrow">' + esc(label) + '</div>'
        + '<div class="v ' + (cls || '') + '">' + value + '</div>'
        + (sub ? '<div class="s">' + sub + '</div>' : '') + '</div>';
}

function noiseBlock(r) {
    if (r.road_noise_db == null) {
        return r.precision === 'exact' || r.precision === 'address'
            ? '<div class="loc-row"><span>Road noise</span><b class="m-tutti">quiet</b></div>'
            : '<div class="loc-row"><span>Road noise</span><span class="muted">needs an exact address</span></div>';
    }
    const db = r.road_noise_db;
    const cls = db > 65 ? 'bad' : db > 60 ? 'warn' : db > 53 ? '' : 'good';
    // 35..75 dB track, with the WHO guideline (53) and the Swiss day limit (60).
    const pos = v => Math.max(0, Math.min(100, (v - 35) / 40 * 100));
    return '<div class="loc-row"><span>Road noise</span><b class="' + cls + '">' + db.toFixed(0) + ' dB'
        + (r.road_noise_night_db != null ? '<small> · ' + r.road_noise_night_db.toFixed(0) + ' night</small>' : '')
        + '</b></div>'
        + '<div class="noise-track"><i style="left:' + pos(db) + '%" class="' + cls + '"></i>'
        + '<span class="mark" style="left:' + pos(53) + '%" title="WHO guideline 53 dB"></span>'
        + '<span class="mark limit" style="left:' + pos(60) + '%" title="Swiss residential limit 60 dB"></span></div>'
        + '<div class="noise-scale"><span>35</span><span>WHO 53</span><span>limit 60</span><span>75 dB</span></div>'
        + (r.rail_noise_db != null && r.rail_noise_db > 35
            ? '<div class="loc-row"><span>Rail noise</span><b>' + r.rail_noise_db.toFixed(0) + ' dB</b></div>' : '');
}

function locationCard(d) {
    const r = d.geo_report;
    if (!r) {
        return '<div class="card"><h3>Location</h3><p class="muted">'
            + (d.evaluated ? 'No location report (location unknown or lookups disabled).'
                           : 'Built when the listing is evaluated.') + '</p></div>';
    }
    const oev = r.oev_class;
    const oevCls = oev === 'A' || oev === 'B' ? 'good' : oev === 'C' ? 'warn' : 'bad';
    const commutes = (r.commutes || []).filter(c => c.minutes != null).map(c =>
        '<div class="loc-row"><span>' + esc(c.label) + '</span><b class="'
        + (c.ok === false ? 'bad' : c.ok ? 'good' : '') + '">' + c.minutes + ' min</b>'
        + '<small class="muted">' + (c.mode === 'walk' ? 'on foot'
            : (c.transfers != null ? c.transfers + ' transfer' + (c.transfers === 1 ? '' : 's') : '')
              + (c.estimated ? ' · estimated' : '')
              + (c.from_stop ? ' · from ' + esc(c.from_stop) : ''))
        + '</small></div>').join('');
    const b = r.building || {};
    const a = r.amenities;
    return '<div class="card"><h3>Location</h3>'
        + (r.precision && r.precision !== 'exact' && r.precision !== 'address'
            ? '<p class="hint" style="margin-bottom:8px">Location known only to the ' + esc(r.precision)
              + ' — figures are for the area, not the building.</p>' : '')
        + '<div class="loc-row"><span>Public transport class</span><b class="' + oevCls + '">'
        + (oev ? oev : (r.oev_checked ? 'none' : '—')) + '</b><small class="muted">A best · D poor</small></div>'
        + noiseBlock(r)
        + (commutes ? '<div class="eyebrow" style="margin:12px 0 6px">Morning commute</div>' + commutes : '')
        + ((r.nearest_stops || []).length
            ? '<div class="loc-row"><span>Nearest stop</span><b>' + esc(r.nearest_stops[0].name) + '</b>'
              + '<small class="muted">' + r.nearest_stops[0].distance_m + ' m</small></div>' : '')
        + (a ? '<div class="loc-row"><span>Walkable</span><span>' + a.supermarkets_600m + ' shops · '
              + a.parks_800m + ' parks · ' + a.schools_800m + ' schools · '
              + a.restaurants_500m + ' cafés</span></div>' : '')
        + (b.year_built || b.heating
            ? '<div class="loc-row"><span>Building</span><span>'
              + [b.year_built ? 'built ' + b.year_built : '', b.storeys ? b.storeys + ' storeys' : '',
                 b.dwellings ? b.dwellings + ' flats' : '', b.heating || ''].filter(Boolean).map(esc).join(' · ')
              + '</span></div>' : '')
        + ((r.missing || []).length
            ? '<p class="hint" style="margin-top:8px">Unavailable: ' + esc(r.missing.join('; ')) + '</p>' : '')
        + '</div>';
}

function marketCard(d) {
    const m = d.market;
    if (!m || !m.n) {
        return '<div class="card"><h3>Market</h3><p class="muted">'
            + esc((m && m.note) || 'No comparable listings yet.') + ' The comparison set '
            + 'grows as your hunts collect listings.</p></div>';
    }
    let bar = '';
    if (m.iqr_per_m2 && m.own_per_m2) {
        const lo = Math.min(m.iqr_per_m2[0], m.own_per_m2) * 0.85;
        const hi = Math.max(m.iqr_per_m2[1], m.own_per_m2) * 1.15;
        const pos = v => ((v - lo) / (hi - lo) * 100).toFixed(1);
        bar = '<div class="iqr"><span class="band" style="left:' + pos(m.iqr_per_m2[0]) + '%;width:'
            + (pos(m.iqr_per_m2[1]) - pos(m.iqr_per_m2[0])) + '%"></span>'
            + '<span class="med" style="left:' + pos(m.median_per_m2) + '%"></span>'
            + '<span class="own ' + (m.own_per_m2 <= m.median_per_m2 ? 'good' : 'bad') + '" style="left:'
            + pos(m.own_per_m2) + '%" title="This listing"></span></div>'
            + '<div class="noise-scale"><span>' + Math.round(lo) + '</span><span>middle half of comparables'
            + '</span><span>' + Math.round(hi) + ' CHF/m²</span></div>';
    }
    return '<div class="card"><h3>Market</h3>'
        + '<div class="loc-row"><span>Median nearby</span><b>' + m.median_per_m2 + ' CHF/m²</b>'
        + '<small class="muted">' + m.n + ' listings within ' + m.radius_km + ' km</small></div>'
        + (m.own_per_m2 ? '<div class="loc-row"><span>This one</span><b class="'
            + (m.own_per_m2 <= m.median_per_m2 ? 'good' : 'bad') + '">' + m.own_per_m2 + ' CHF/m²</b>'
            + '<small class="muted">cheaper than ' + Math.round((1 - m.percentile) * 100)
            + '% of comparables</small></div>' : '')
        + (m.expected_price ? '<div class="loc-row"><span>At the median</span><b>' + chf(m.expected_price)
            + ' CHF</b></div>' : '')
        + bar
        + (m.n < 3 ? '<p class="hint" style="margin-top:8px">Very few comparables — weak evidence.</p>' : '')
        + '</div>';
}

function rating(label, value) {
    if (value == null) return '';
    const pct = Math.max(0, Math.min(5, value)) / 5 * 100;
    const cls = value >= 4 ? 'good' : value >= 3 ? '' : 'bad';
    return '<div class="hbar"><span class="hl">' + esc(label) + '</span>'
        + '<span class="ht"><i class="' + cls + '" style="width:' + pct + '%"></i></span>'
        + '<span class="hv">' + value + '/5</span></div>';
}

function photoCard(d) {
    const a = d.image_analysis;
    if (!a) {
        return '<div class="card"><h3>Photos</h3><p class="muted">Not analysed. Set a photo '
            + 'analysis model in Settings → Real estate and switch it on for the hunt.</p></div>';
    }
    if (a.error) {
        return '<div class="card"><h3>Photos</h3><p class="muted">Analysis unavailable: '
            + esc(a.error) + '</p></div>';
    }
    return '<div class="card"><h3>Photos <small class="muted">· ' + (a.images_analysed || '?')
        + ' analysed</small></h3>'
        + '<p class="prose" style="margin-bottom:10px">' + esc(a.summary || '') + '</p>'
        + rating('Condition', a.condition) + rating('Kitchen', a.kitchen)
        + rating('Bathroom', a.bathroom) + rating('Light', a.light)
        + [['renovation', 'Renovation'], ['view', 'View'], ['outdoor_space', 'Outside'], ['flooring', 'Floors']]
            .filter(([k]) => a[k]).map(([k, l]) =>
                '<div class="loc-row"><span>' + l + '</span><span>' + esc(String(a[k])) + '</span></div>').join('')
        + ((a.red_flags || []).length ? '<div class="flags">' + a.red_flags.map(f =>
            '<span class="pill bad">' + esc(String(f)) + '</span>').join('') + '</div>' : '')
        + (a.staged_or_render ? '<p class="hint" style="color:var(--peach)">Photos look staged or rendered.</p>' : '')
        + '</div>';
}

function factsGrid(d) {
    const p = d.property_details || {};
    const building = (d.geo_report || {}).building || {};
    const rows = [
        ['Rent net', p.rent_net != null ? chf(p.rent_net) + ' + ' + chf(p.rent_charges || 0) + ' charges' : null],
        ['Floor', p.floor != null ? (p.floor === 0 ? 'ground' : p.floor) : null],
        ['Built', p.year_built || building.year_built
            ? (p.year_built || building.year_built) + (p.year_renovated ? ', renovated ' + p.year_renovated : '')
              + (!p.year_built && building.year_built ? ' (register)' : '') : null],
        ['Available', p.available_from],
        ['Address', p.address],
        ['Bathrooms', p.bathrooms],
        ['Features', (p.features || []).map(f => f.replace('_', ' ')).join(', ') || null],
        ['Advertiser', d.seller_name || p.agency],
        ['Flags', [p.is_temporary ? 'temporary' : '', p.is_furnished ? 'furnished' : ''].filter(Boolean).join(', ') || null],
        ['Via', p.via && p.via !== d.platform ? p.via : null],
    ].filter(([, v]) => v != null && v !== '');
    return '<div class="facts">' + rows.map(([k, v]) =>
        '<div><span class="eyebrow">' + esc(k) + '</span><span>' + esc(String(v)) + '</span></div>').join('') + '</div>';
}

function renderHomeDetail() {
    destroyMiniMap();
    const el = document.getElementById('home-detail');
    const d = homeDetail;
    if (!d || d.error) {
        el.innerHTML = '<div class="empty">' + (homes.length ? 'Select a home.' : '') + '</div>';
        return;
    }
    const index = homes.findIndex(x => x.id === d.id);
    const url = safeUrl(d.url);
    const pros = ((d.property_details || {}).pros || []);
    const cons = ((d.property_details || {}).cons || []);
    const filterRows = Object.values(d.filter_results || {}).map(r =>
        '<div class="qa"><span class="mark ' + (r && r.passed ? 'y">✓' : 'n">✕') + '</span><span>'
        + (r && r.question ? '<b>' + esc(r.question) + '</b> ' : '') + esc((r && r.reason) || '')
        + '</span></div>').join('');
    const also = (d.also_listed || []).map(c =>
        '<a class="pill m-' + esc(c.platform) + '" href="' + safeUrl(c.url) + '" target="_blank" rel="noopener">'
        + esc(c.platform) + ' · ' + chf(c.price) + '</a>').join(' ');

    el.innerHTML =
        '<div class="detail-head">'
        + '<span class="pill m-' + esc(d.platform) + '">' + esc(d.platform) + '</span>'
        + '<span>' + esc(huntName(d.search_item_id)) + '</span>'
        + '<span class="muted">· seen ' + esc(relativeTime(d.scraped_at)) + '</span>'
        + '<span class="pos">' + (index + 1) + ' / ' + homes.length + '</span>'
        + '<button class="round-btn" onclick="stepHome(-1)" aria-label="Previous home">↑</button>'
        + '<button class="round-btn" onclick="stepHome(1)" aria-label="Next home">↓</button>'
        + '</div>'
        + '<div class="detail-body">'
        + '<div id="home-gallery">' + gallery(d) + '</div>'
        + (url ? '<a class="dt-title" href="' + url + '" target="_blank" rel="noopener">' + esc(d.title)
               + '<span style="font-size:15px">↗</span></a>'
             : '<div class="dt-title">' + esc(d.title) + '</div>')
        + ((d.property_details || {}).url_is_search_page
            ? '<p class="hint" style="margin:-10px 0 14px">The link opens the source\'s search page; '
              + 'the listing is near the top.</p>' : '')
        + (d.original ? '<p class="hint" style="margin:-8px 0 14px">Duplicate of '
            + '<a href="#" onclick="selectHome(' + d.original.id + ');return false">#' + d.original.id
            + ' on ' + esc(d.original.platform) + '</a> — not evaluated separately.</p>' : '')

        + '<div class="hero">'
        + stat(rentUnit(d).includes('mo') ? 'Rent' : 'Price', chf(d.price) + '<small>' + rentUnit(d) + '</small>',
               d.price_per_m2 ? d.price_per_m2 + ' CHF/m²' : '')
        + stat('Size', (d.rooms ? d.rooms + '<small> rm</small>' : '—'),
               d.living_area_m2 ? Math.round(d.living_area_m2) + ' m²' : 'area unknown')
        + stat('Score', d.score != null ? Math.round(d.score) : '—',
               d.passed_filters ? 'passed' : d.evaluated ? (d.eval_reasoning || '').startsWith('Prefiltered')
                   ? 'prefiltered' : 'below the bar' : 'pending', scoreClass(d.score))
        + '</div>'

        + '<div class="metrics">'
        + '<div><div class="eyebrow">Fair price</div><div>' + (d.estimated_value ? '≈ ' + chf(d.estimated_value) + rentUnit(d) : '—') + '</div></div>'
        + '<div><div class="eyebrow">Factor</div><div class="' + (d.value_factor >= 1 ? 'm-tutti' : '') + '">'
        + (d.value_factor != null ? d.value_factor.toFixed(2) + 'x' : '—') + '</div></div>'
        + '<div><div class="eyebrow">Confidence</div>'
        + '<div class="bar"><i style="width:' + Math.round((d.confidence || 0) * 100) + '%"></i></div>'
        + '<div class="s muted">' + Math.round((d.confidence || 0) * 100) + '%</div></div>'
        + '</div>'

        + (pros.length || cons.length ? '<div class="two-col procon">'
            + '<div><div class="eyebrow">For</div>' + pros.map(x => '<div class="qa"><span class="mark y">+</span><span>' + esc(x) + '</span></div>').join('') + '</div>'
            + '<div><div class="eyebrow">Against</div>' + cons.map(x => '<div class="qa"><span class="mark n">−</span><span>' + esc(x) + '</span></div>').join('') + '</div>'
            + '</div>' : '')
        + '<div class="eyebrow" style="margin-top:16px">Model reasoning</div>'
        + '<p class="prose">' + esc(d.eval_reasoning || 'Not evaluated yet.') + '</p>'

        + factsGrid(d)

        + '<div class="home-cards">'
        + locationCard(d)
        + '<div class="card mini-card"><h3>Map</h3><div id="home-mini-map" class="mini-map"></div></div>'
        + marketCard(d)
        + photoCard(d)
        + '</div>'

        + (filterRows ? '<div class="eyebrow" style="margin-top:20px">Questions</div><div style="margin-top:8px">' + filterRows + '</div>' : '')
        + (also ? '<div class="eyebrow" style="margin-top:18px">Also listed on</div><div class="detected" style="margin-top:7px">' + also + '</div>' : '')

        + '<div class="listing-text"><div class="eyebrow">Listing text · ' + esc(d.platform) + '</div>'
        + '<div class="card"><pre>' + esc(d.description || '(no description)') + '</pre></div></div>'
        + '</div>'

        + '<div class="actions">'
        + shortlistButton(d, 'triageHome')
        + '<button class="btn danger" onclick="triageHome(' + d.id + ', \'dismiss\')">Dismiss</button>'
        + unpassButton(d, 'triageHome')
        + '<button class="btn tertiary" onclick="reevaluateHome(' + d.id + ')">Re-evaluate</button>'
        + '<span class="keys">↵ open · S shortlist · D dismiss · U unpass · J / K next · ← → photos</span>'
        + '</div>';

    buildMiniMap(d);
}

function stepHome(delta) {
    if (!homes.length) return;
    const index = homes.findIndex(h => h.id === selectedHomeId);
    const next = homes[Math.min(Math.max(index + delta, 0), homes.length - 1)];
    if (next) selectHome(next.id);
}

// Same rules as Deals (see runTriage in utils.js): forward actions move on,
// undo stays, and a home leaves the list only when it no longer matches.
async function triageHome(id, action) {
    const before = homes.length;
    const [kept, select] = await runTriage(homes, id, action, homeFilters.verdicts);
    homes = kept;
    homeTotal -= before - homes.length;
    delete homeDetailCache[id];
    selectedHomeId = select;
    document.getElementById('home-count').textContent =
        homes.length + (homeTotal > homes.length ? ' of ' + homeTotal : '') + ' matching';
    document.getElementById('nav-homes').textContent = homeTotal || '';
    if (homeView === 'map') renderHomeMap(); else renderHomeList();
    loadHomeDetail();
}

async function reevaluateHome(id) {
    await fetch(API + '/api/properties/' + id + '/reevaluate', { method: 'POST' });
    delete homeDetailCache[id];
    const status = document.querySelector('#home-detail .keys');
    if (status) status.textContent = 'Queued for evaluation — refresh in a minute.';
}

// ─── Filters ───────────────────────────────────────────────

function activeHomeFilterCount() {
    let n = homeFilters.hunts.length + homeFilters.sources.length;
    if (homeFilters.verdicts.join() !== 'passed') n++;
    ['maxPrice', 'minRooms', 'minArea', 'maxCommute', 'maxNoise', 'minScore', 'listedWithinHours']
        .forEach(k => { if (homeFilters[k] != null && homeFilters[k] !== '') n++; });
    return n;
}

function toggleHomeFilters() {
    homeFiltersOpen = !homeFiltersOpen;
    const panel = document.getElementById('home-filters');
    panel.hidden = !homeFiltersOpen;
    document.getElementById('home-filter-btn').setAttribute('aria-expanded', String(homeFiltersOpen));
    if (homeFiltersOpen) renderHomeFilters();
}

function homeChips(label, options, selected, handler) {
    return '<div class="fgroup"><div class="eyebrow">' + esc(label) + '</div><div class="fchips">'
        + options.map(o => '<button class="chip' + (selected.includes(o.value) ? ' on' : '') + '"'
            + ' onclick="' + handler + '(' + JSON.stringify(o.value).replace(/"/g, '&quot;') + ')">'
            + esc(o.label) + '</button>').join('')
        + '</div></div>';
}

function homeNumber(label, key, placeholder, unit) {
    const value = homeFilters[key];
    return '<label class="fnum"><span class="eyebrow">' + esc(label) + '</span>'
        + '<span class="fnum-in"><input type="number" step="any" inputmode="decimal" placeholder="' + esc(placeholder) + '"'
        + ' value="' + (value == null ? '' : esc(String(value))) + '"'
        + ' oninput="setHomeNumber(\'' + key + '\', this.value)">'
        + (unit ? '<small>' + esc(unit) + '</small>' : '') + '</span></label>';
}

function renderHomeFilters() {
    const el = document.getElementById('home-filters');
    el.className = 'filters';
    el.innerHTML =
        homeChips('Hunt', propertyHunts().map(h => ({ label: h.name, value: h.id })), homeFilters.hunts, 'toggleHomeHunt')
        + homeChips('Source', HOME_SOURCES.map(m => ({ label: m, value: m })), homeFilters.sources, 'toggleHomeSource')
        + homeChips('Verdict', [
            { label: 'Passed', value: 'passed' }, { label: 'Near miss', value: 'near_miss' },
            { label: 'Right kind', value: 'relevant' }, { label: 'Shortlisted', value: 'shortlisted' },
            { label: 'Prefiltered', value: 'prefiltered' }, { label: 'Pending', value: 'pending' },
            { label: 'Unpassed', value: 'unpassed' },
            { label: 'Dismissed', value: 'dismissed' },
        ], homeFilters.verdicts, 'toggleHomeVerdict')
        + '<div class="fdiv"></div>'
        + '<div class="fnums">'
        + homeNumber('Max price', 'maxPrice', 'any', 'CHF')
        + homeNumber('Min rooms', 'minRooms', 'any', '')
        + homeNumber('Min area', 'minArea', 'any', 'm²')
        + homeNumber('Max commute', 'maxCommute', 'any', 'min')
        + homeNumber('Max road noise', 'maxNoise', 'any', 'dB')
        + homeNumber('Min score', 'minScore', 'any', '/100')
        + homeNumber('Listed within', 'listedWithinHours', 'any', 'h')
        + '</div>'
        + '<div class="fdiv"></div>'
        + '<div class="ffoot">'
        + '<select style="width:auto" onchange="setHomeSort(this.value)">'
        + [['scraped_at', 'Newest first'], ['score', 'Best score'], ['value_factor', 'Best value'],
           ['price', 'Lowest price'], ['price_per_m2', 'Lowest CHF/m²'], ['commute', 'Shortest commute']]
            .map(([v, l]) => '<option value="' + v + '"' + (homeFilters.sort === v ? ' selected' : '') + '>' + l + '</option>').join('')
        + '</select>'
        + '<span class="matches">' + homeTotal + ' matching</span>'
        + '<button class="btn sm tertiary" onclick="resetHomeFilters()">Reset</button>'
        + '</div>';
    document.getElementById('home-filter-count').textContent =
        activeHomeFilterCount() ? '(' + activeHomeFilterCount() + ')' : '';
}

function applyHomeFilters(rerender = true) {
    saveHomeFilters();
    if (rerender && homeFiltersOpen) renderHomeFilters();
    clearTimeout(homeSearchTimer);
    homeSearchTimer = setTimeout(() => loadHomes(false), rerender ? 0 : 300);
}

function toggleHomeHunt(id) { toggleIn(homeFilters.hunts, id); applyHomeFilters(); }
function toggleHomeSource(m) { toggleIn(homeFilters.sources, m); applyHomeFilters(); }
function toggleHomeVerdict(v) { toggleIn(homeFilters.verdicts, v); applyHomeFilters(); }
function setHomeSort(v) { homeFilters.sort = v; applyHomeFilters(); }

// Typing must not re-render the panel, or the caret jumps out of the field.
function setHomeNumber(key, value) {
    homeFilters[key] = value === '' ? null : Number(value);
    document.getElementById('home-filter-count').textContent =
        activeHomeFilterCount() ? '(' + activeHomeFilterCount() + ')' : '';
    applyHomeFilters(false);
}

function resetHomeFilters() {
    homeFilters = { ...DEFAULT_HOME_FILTERS };
    document.getElementById('home-search').value = '';
    applyHomeFilters();
}

document.getElementById('home-search').addEventListener('input', e => {
    homeFilters.q = e.target.value.trim();
    applyHomeFilters(false);
});

// ─── Keyboard ──────────────────────────────────────────────

document.addEventListener('keydown', e => {
    if (currentScreen !== 'homes' || !homeDetail) return;
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
    if (typing || e.metaKey || e.ctrlKey || e.altKey) return;
    const k = e.key.toLowerCase();
    if (k === 'j') { e.preventDefault(); stepHome(1); }
    else if (k === 'k') { e.preventDefault(); stepHome(-1); }
    else if (k === 's') { e.preventDefault(); triageHome(homeDetail.id, toggleShortlistAction(homeDetail)); }
    else if (k === 'd') { e.preventDefault(); triageHome(homeDetail.id, 'dismiss'); }
    else if (k === 'u' && (homeDetail.passed_filters || homeDetail.unpassed)) {
        e.preventDefault();
        triageHome(homeDetail.id, homeDetail.unpassed ? 'repass' : 'unpass');
    }
    else if (e.key === 'ArrowRight') { e.preventDefault(); stepPhoto(1); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); stepPhoto(-1); }
    else if (e.key === 'Enter') {
        const url = safeUrl(homeDetail.url);
        if (url) window.open(url, '_blank', 'noopener');
    }
});
