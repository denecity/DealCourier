// A hunt's workspace: Inbox · Map · Shortlist · Analytics · Pipeline · Settings.
//
// Inbox and Map are one generic list. What a row shows, what can be filtered
// and sorted, all comes from the hunt's columns as /items describes them, so
// a flat hunt and a lamp hunt use the same code. The detail (right of the
// list, full screen on a phone, a bottom sheet over the map) is shared too.
// Triage keeps you where you are: a listing you shortlist, dismiss or label
// out of the current view stays selected (dimmed) until you pick another.

const TABS = [['inbox', 'Inbox'], ['map', 'Map'], ['shortlist', 'Shortlist'], ['analytics', 'Analytics'],
              ['pipeline', 'Pipeline'], ['settings', 'Settings']];
const SHOW = [['passed', 'Passed'], ['near', 'Near misses'], ['failed', 'Failed'], ['rejected', 'Rejected'],
              ['new', 'Pending'], ['shortlisted', 'Shortlisted'], ['unpassed', 'Unpassed'], ['dismissed', 'Dismissed']];
const STAGES = [['', 'Shortlisted'], ['contacted', 'Contacted'], ['viewing', 'Viewing'], ['applied', 'Applied'],
                ['done', 'Done'], ['missed', 'Missed']];
// Missed (tried, did not get it) stays shortlisted but drops its star.
const starred = r => r.shortlisted && r.stage !== 'missed';
const NO_FILTER = { show: ['passed'], q: '', unseen: false, label: [], min: {}, max: {}, is: {}, sort: 'matched_at',
                    dir: 'desc' };
const LABELS = [['good', 'Good'], ['maybe', 'Maybe'], ['bad', 'Bad']];
const LABEL_MARK = { good: ['good', '✓ good'], maybe: ['warn', '? maybe'], bad: ['bad', '✕ bad'] };
// Shown in the hero or the why, so not again among the facts.
const IN_HERO = ['price', 'rank', 'percentile', 'rarity_days', 'estimated_value', 'value_factor', 'distance_km',
                 'expected_price', 'confidence'];
// Bookkeeping a source keeps on its listings, not facts about the thing.
const HIDDEN_FACTS = ['thumbnail', 'image_hash', 'listed_at', 'auction_end_at', 'url_is_search_page', 'from_email',
                      'price_update', 'source_note', 'alert_name'];

let ws = null;

function enterWorkspace(r) {
    if (!ws || ws.id !== r.id) {
        leaveWorkspace();
        ws = { id: r.id, rows: [], columns: [], display: [], total: 0, sel: null, detail: null, photo: 0,
               f: { ...structuredClone(NO_FILTER), ...(remember('dc-filter-' + r.id) || {}) } };
    }
    ws.hunt = itemsCache.find(i => i.id === r.id);
    if (!ws.hunt) {
        document.getElementById('main').innerHTML = '<div class="empty">No such hunt.</div>';
        return;
    }
    ws.tab = TABS.some(([t]) => t === r.tab) ? r.tab : 'inbox';
    // From an alert: opened once the list is in (so it is marked seen).
    if (r.listing) {
        ws.open = r.listing;
        history.replaceState(null, '', '#/hunt/' + r.id + '/' + ws.tab);
    }
    paintWorkspace();
}

function leaveWorkspace() {
    destroyMaps();
    document.getElementById('app').classList.remove('detail-open');
    ws = null;
}

// From the poll: new listings arrived somewhere.
function refreshWorkspace() {
    ws.hunt = itemsCache.find(i => i.id === ws.id) || ws.hunt;
    if (ws.tab === 'inbox' || ws.tab === 'map') loadItems(true);
}

function paintWorkspace() {
    destroyMaps();
    const h = ws.hunt, tab = ws.tab, listed = ['inbox', 'map', 'shortlist'].includes(tab);
    document.getElementById('main').innerHTML = '<div class="ws ws-' + tab + '">'
        + '<header class="ws-head"><div><a class="eyebrow" href="#/">Hunts</a>'
        + '<h1 class="screen-title">' + esc(h.name) + (h.enabled ? '' : ' <span class="pill">paused</span>') + '</h1></div>'
        + '<nav class="tabs">' + TABS.map(([t, label]) => '<a class="tab' + (t === tab ? ' on' : '') + '"'
            + ' href="#/hunt/' + h.id + '/' + t + '">' + label + '</a>').join('') + '</nav>'
        + '<button class="btn sm" onclick="runHunt()">Run now</button></header>'
        + '<div class="ws-body" id="ws-body">'
        + (tab === 'inbox' || tab === 'map' ? '<section class="queue">' + toolbar()
            + (tab === 'map' ? '<div id="map" class="map"></div>' : '<div class="queue-list" id="list"></div>')
            + '</section>' : '')
        + (tab === 'shortlist' ? '<section class="board" id="board"></section>' : '')
        + (listed ? '<section class="detail" id="detail"></section>' : '')
        + '</div></div>';
    const body = document.getElementById('ws-body');
    if (tab === 'analytics') return renderAnalytics(body);
    if (tab === 'pipeline') return renderPipeline(body);
    if (tab === 'settings') return renderHuntSettings(body);
    attachSwipe(document.getElementById('detail'));
    if (tab === 'shortlist') loadBoard();
    else loadItems(true);
    if (tab === 'map') openMap();
    renderDetail();
}

async function runHunt() {
    await api('/scheduler/hunts/' + ws.id + '/run', 'POST');
}

// ─── The list ──────────────────────────────────────────────

function toolbar() {
    const f = ws.f;
    const active = (f.show.join() !== 'passed') + f.unseen + (f.label || []).length
        + Object.keys(f.min).length + Object.keys(f.max).length + Object.keys(f.is).length;
    return '<div class="queue-tools">'
        + '<input type="search" class="round" placeholder="Search" aria-label="Search" value="' + esc(f.q) + '"'
        + ' oninput="setQuery(this.value)">'
        + '<button class="btn sm" onclick="toggleFilters()">Filters' + (active ? ' (' + active + ')' : '') + '</button>'
        + '<span class="count" id="count"></span></div>'
        + '<div class="views">' + (ws.hunt.views || []).map((v, i) =>
            '<span class="view"><button class="chip" onclick="applyView(' + i + ')">' + esc(v.name) + '</button>'
            + '<button class="x" onclick="deleteView(' + i + ')" aria-label="Delete view">×</button></span>').join('')
        + '<button class="chip ghost" onclick="saveView()">+ Save view</button></div>'
        + '<div class="filters" id="filters" hidden></div>';
}

function itemQuery() {
    const p = new URLSearchParams(), f = ws.f;
    f.show.forEach(s => p.append('show', s));
    if (f.q) p.set('q', f.q);
    if (f.unseen) p.set('unseen', 'true');
    (f.label || []).forEach(l => p.append('label', l));
    for (const op of ['min', 'max', 'is']) {
        for (const [name, value] of Object.entries(f[op])) p.set(op + '.' + name, value);
    }
    return p;
}

async function loadItems(keep) {
    const p = itemQuery(), id = ws.id;
    p.set('sort', ws.f.sort);
    p.set('dir', ws.f.dir);
    p.set('limit', '200');
    const data = await api('/hunts/' + id + '/items?' + p);
    if (!ws || ws.id !== id || data.error) return;
    // A selected listing triaged out of the view stays put until you move on,
    // even when new listings arrive meanwhile.
    const held = keep && !data.rows.some(r => r.id === ws.sel) ? ws.rows.findIndex(r => r.id === ws.sel) : -1;
    if (held >= 0) data.rows.splice(Math.min(held, data.rows.length), 0, ws.rows[held]);
    Object.assign(ws, { rows: data.rows, total: data.total, columns: data.columns, display: data.display });
    renderList();
    if (ws.open) {
        const open = ws.open;
        ws.open = null;
        return selectItem(open);
    }
    // New listings arriving must never steal the selection out from under you.
    if (keep && ws.rows.some(r => r.id === ws.sel)) return;
    if (!isPhone() && ws.rows.length) selectItem(ws.rows[0].id);
    else if (!ws.detail) renderDetail();
}

function colOf(name) { return ws.columns.find(c => c.name === name); }

function renderList() {
    const count = document.getElementById('count');
    if (count) count.textContent = ws.rows.length + (ws.total > ws.rows.length ? ' of ' + ws.total : '');
    const el = document.getElementById('list');
    if (!el) return;
    el.innerHTML = ws.rows.length ? ws.rows.map(rowHtml).join('')
        : '<div class="empty"><p>Nothing matches.</p>'
          + '<button class="btn sm" onclick="resetFilter()">Reset filters</button></div>';
}

function age(r) {
    const end = parseUtc(r.auction_end_at);
    if (end && end > Date.now()) return { text: 'ends in ' + duration((end - Date.now()) / 3600000), cls: 'soon' };
    const d = parseUtc(r.listed_at || r.matched_at);
    if (!d) return { text: '', cls: '' };
    const hours = (Date.now() - d) / 3600000;
    // Under six hours is the window where being first actually matters.
    return { text: duration(hours) + ' ago', cls: hours <= 6 ? 'fresh' : '' };
}

function rankClass(rank) {
    if (rank == null) return '';
    return rank >= (ws.hunt.threshold ?? 60) ? 'good' : 'warn';
}

function rowHtml(r) {
    const a = age(r);
    const shown = ws.display.map(colOf).filter(c => c && r[c.name] != null).map(c => c.name === 'rank'
        ? '<span class="pill score ' + rankClass(r.rank) + '">' + num(r.rank, 0) + '</span>'
        // A place's minutes and a bare number need their name; "4.1 km" does not.
        : '<span>' + (c.unit === 'min' || !c.unit ? esc(c.label) + ' ' : '') + esc(fmt(c, r[c.name], r))
          + '</span>').join('');
    const badge = r.dismissed ? 'dismissed' : r.unpassed ? 'unpassed' : r.status === 'gone' ? 'gone'
        : { failed: 'failed', rejected: 'rejected', new: 'pending' }[r.state];
    const mark = LABEL_MARK[r.label];
    return '<div class="item' + (r.id === ws.sel ? ' on' : '') + (r.seen ? '' : ' unseen')
        + (belongs(r) ? '' : ' leaving') + '" data-id="' + r.id + '"'
        + ' onclick="selectItem(' + r.id + ')">' + thumbHtml(r.image)
        + '<div class="d-body"><div class="d-line"><span class="d-title">' + (starred(r) ? '★ ' : '') + esc(r.title)
        + '</span><span class="d-price">' + esc(money(r.price, r.currency, r.price_period)) + '</span></div>'
        + '<div class="d-meta"><span class="d-age ' + a.cls + '">' + esc(a.text) + '</span>'
        + '<span class="m-' + esc(r.source) + '">' + esc(r.source) + '</span>' + shown
        + (mark ? '<span class="pill ' + mark[0] + '">' + mark[1] + '</span>' : '')
        + (r.stage ? '<span class="pill info">' + esc(r.stage) + '</span>' : '')
        + (badge ? '<span class="pill">' + badge + '</span>' : '') + '</div>'
        + '<div class="d-sub">' + esc([r.postcode, r.place].filter(Boolean).join(' '))
        + (r.reject_reason ? ' · ' + esc(r.reject_reason) : '') + '</div></div></div>';
}

// ─── Filters and saved views ───────────────────────────────

function toggleFilters() {
    const el = document.getElementById('filters');
    el.hidden = !el.hidden;
    renderFilters();
}

function renderFilters() {
    const el = document.getElementById('filters');
    if (!el || el.hidden) return;
    const f = ws.f, numbers = ws.columns.filter(c => c.type === 'number');
    const option = (value, label, current) =>
        '<option value="' + esc(value) + '"' + (current === value ? ' selected' : '') + '>' + esc(label) + '</option>';
    const all = SHOW.every(([v]) => f.show.includes(v));
    el.innerHTML = '<div class="fgroup"><div class="eyebrow">Show</div>'
        + chips([['all', 'All']].concat(SHOW), all ? ['all'].concat(f.show) : f.show, 'toggleShow') + '</div>'
        + '<div class="fgroup"><div class="eyebrow">Your label</div>'
        + chips(LABELS.concat([['unrated', 'Unlabelled']]), f.label || [], 'toggleLabelFilter') + '</div>'
        + '<div class="row">' + switchHtml(f.unseen, 'Only unseen', 'toggleUnseen(this)') + '<span>Only unseen</span></div>'
        + '<div class="fnums">' + numbers.map(c => '<label class="fnum"><span class="eyebrow">' + esc(c.label)
            + '</span><span class="fnum-in">' + ['min', 'max'].map(op => '<input type="number" step="any"'
                + ' placeholder="' + op + '" value="' + esc(f[op][c.name] ?? '') + '"'
                + ' oninput="setBound(\'' + op + '\', \'' + c.name + '\', this.value)">').join('') + '</span></label>').join('')
        + ws.columns.filter(c => c.type === 'bool').map(c => '<label class="fnum"><span class="eyebrow">' + esc(c.label)
            + '</span><select onchange="setBound(\'is\', \'' + c.name + '\', this.value)">'
            + [['', 'any'], ['true', 'yes'], ['false', 'no']].map(([v, l]) => option(v, l, f.is[c.name] ?? '')).join('')
            + '</select></label>').join('') + '</div>'
        + '<div class="ffoot"><select onchange="setSort(this.value)" aria-label="Sort by">'
        + [['matched_at', 'Newest']].concat(numbers.map(c => [c.name, c.label])).map(([v, l]) => option(v, l, f.sort)).join('')
        + '</select><button class="btn sm" onclick="flipDir()">' + (f.dir === 'asc' ? '↑ ascending' : '↓ descending')
        + '</button><button class="btn sm tertiary" onclick="resetFilter()">Reset</button></div>';
}

function applyFilter(rerender, delay) {
    remember('dc-filter-' + ws.id, ws.f);
    if (rerender) renderFilters();
    later('items', delay || 0, () => {
        loadItems(false);
        if (ws.tab === 'map') loadPoints();
    });
}

function toggleShow(value) {
    // All: every state at once; again: back to the default.
    if (value === 'all') ws.f.show = SHOW.every(([v]) => ws.f.show.includes(v)) ? [...NO_FILTER.show] : SHOW.map(([v]) => v);
    else toggleIn(ws.f.show, value);
    if (!ws.f.show.length) ws.f.show = ['passed'];
    applyFilter(true);
}

function toggleLabelFilter(value) {
    ws.f.label = ws.f.label || [];
    toggleIn(ws.f.label, value);
    applyFilter(true);
}

function toggleUnseen(button) { ws.f.unseen = setToggle(button, !ws.f.unseen); applyFilter(false); }
function setSort(value) { ws.f.sort = value; applyFilter(false); }
function flipDir() { ws.f.dir = ws.f.dir === 'asc' ? 'desc' : 'asc'; applyFilter(true); }
function setQuery(value) { ws.f.q = value.trim(); applyFilter(false, 250); }

// Typing must not re-render the panel, or the caret jumps out of the field.
function setBound(op, name, value) {
    if (value === '') delete ws.f[op][name]; else ws.f[op][name] = value;
    applyFilter(false, 400);
}

function resetFilter() {
    ws.f = structuredClone(NO_FILTER);
    remember('dc-filter-' + ws.id, ws.f);
    paintWorkspace();
}

// Saved views live on the hunt, so they follow you from the desktop to the phone.
function applyView(i) {
    ws.f = { ...structuredClone(NO_FILTER), ...structuredClone(ws.hunt.views[i].filter) };
    remember('dc-filter-' + ws.id, ws.f);
    paintWorkspace();
}

async function saveView() {
    const name = prompt('Name this view');
    if (name && name.trim()) await saveViews((ws.hunt.views || []).concat([{ name: name.trim(), filter: ws.f }]));
}

async function deleteView(i) {
    if (!confirm('Delete the view "' + ws.hunt.views[i].name + '"?')) return;
    await saveViews(ws.hunt.views.filter((_, n) => n !== i));
}

async function saveViews(views) {
    const res = await api('/search-items/' + ws.id, 'PUT', { views });
    if (res.error) return alert(res.error);
    ws.hunt.views = res.views;
    paintWorkspace();
}

// ─── Detail ────────────────────────────────────────────────

async function selectItem(id) {
    if (id !== ws.sel) pruneLeaving(id);
    ws.sel = id;
    document.getElementById('app').classList.add('detail-open');
    markSelected();
    const d = await api('/hunts/' + ws.id + '/items/' + id);
    if (!ws || ws.sel !== id) return;   // a slow answer for a listing you moved past
    ws.detail = d.error ? null : d;
    ws.photo = 0;
    renderDetail();
    const row = ws.rows.find(r => r.id === id);
    if (row && !row.seen) {
        row.seen = true;
        api('/listings/' + id + '/triage?hunt_id=' + ws.id, 'POST', { seen: true });
        const card = huntsCache.find(h => h.id === ws.id);
        if (card && card.unseen && row.state === 'passed' && !row.dismissed) card.unseen--;
        renderRail();
        markSelected();
    }
}

// A listing triaged out of the view stays until you move on; then it goes.
function pruneLeaving(next) {
    const kept = ws.rows.filter(r => r.id === next || belongs(r));
    if (kept.length === ws.rows.length) return;
    ws.total -= ws.rows.length - kept.length;
    ws.rows = kept;
    if (ws.tab === 'shortlist') renderBoard(); else renderList();
    if (ws.tab === 'map') loadPoints();
}

function markSelected() {
    document.querySelectorAll('[data-id]').forEach(el => {
        const row = ws.rows.find(r => r.id === +el.dataset.id);
        el.classList.toggle('on', +el.dataset.id === ws.sel);
        el.classList.toggle('unseen', !!row && !row.seen);
        el.classList.toggle('leaving', !!row && !belongs(row));
    });
    highlightMarker();
}

function closeDetail() {
    document.getElementById('app').classList.remove('detail-open');
}

function flags() {
    const r = ws.detail.row;
    return { shortlisted: !!r.shortlisted_at, unpassed: !!r.unpassed_at, passed: r.state === 'passed',
             dismissed: !!r.dismissed_at };
}

function renderDetail() {
    const el = document.getElementById('detail');
    if (!el) return;
    destroyMiniMap();
    const d = ws.detail;
    if (!d) {
        el.innerHTML = '<div class="empty">' + (ws.rows.length ? 'Select a listing.' : '') + '</div>';
        return;
    }
    const l = d.listing, url = safeUrl(l.url), index = ws.rows.findIndex(r => r.id === l.id);
    el.innerHTML = '<div class="detail-head">'
        + '<button class="round-btn back" onclick="closeDetail()" aria-label="Back">‹</button>'
        + '<span class="pill m-' + esc(l.source) + '">' + esc(l.source) + '</span>'
        + '<span class="muted">found ' + relativeTime(d.row.matched_at) + (l.status === 'gone' ? ' · gone' : '') + '</span>'
        + '<span class="pos">' + (index >= 0 ? (index + 1) + ' / ' + ws.rows.length : '') + '</span>'
        + '<button class="round-btn" onclick="step(-1)" aria-label="Previous">↑</button>'
        + '<button class="round-btn" onclick="step(1)" aria-label="Next">↓</button></div>'
        + '<div class="detail-body"><div id="gallery">' + gallery(l) + '</div>'
        + (url ? '<a class="dt-title" href="' + url + '" target="_blank" rel="noopener">' + esc(l.title) + ' ↗</a>'
               : '<div class="dt-title">' + esc(l.title) + '</div>')
        + hero(d) + pins(d) + '<div id="feedback">' + feedback(d) + '</div>' + why(d) + facts(d) + report(d)
        + changes(d) + notes(d)
        + '<div class="listing-text"><div class="eyebrow">Listing text · ' + esc(l.source) + '</div>'
        + '<div class="card"><pre>' + esc(l.text || '(no description)') + '</pre></div></div></div>'
        + actionsBar();
    buildMiniMap(d);
}

function photos(l) {
    return (l.images || []).length ? l.images : (l.attributes || {}).thumbnail ? [l.attributes.thumbnail] : [];
}

function gallery(l) {
    const urls = photos(l);
    if (!urls.length) return '<div class="gallery"><div class="g-main blank"></div></div>';
    const i = Math.min(ws.photo, urls.length - 1);
    return '<div class="gallery"><div class="g-stage"><img class="g-main zoomable" alt="Photo ' + (i + 1) + ' of '
        + urls.length + '" title="Click for full screen" onclick="openLightbox(photos(ws.detail.listing), ws.photo)"'
        + ' src="' + safeUrl(urls[i]) + '" onerror="this.classList.add(\'blank\');this.removeAttribute(\'src\')">'
        + (urls.length > 1 ? '<button class="g-nav prev" onclick="stepPhoto(-1)" aria-label="Previous photo">‹</button>'
            + '<button class="g-nav next" onclick="stepPhoto(1)" aria-label="Next photo">›</button>'
            + '<span class="g-count">' + (i + 1) + ' / ' + urls.length + '</span>' : '') + '</div>'
        + (urls.length > 1 ? '<div class="g-strip">' + urls.slice(0, 24).map((u, n) =>
            '<img loading="lazy" alt="" class="' + (n === i ? 'on' : '') + '" src="' + safeUrl(u) + '"'
            + ' onclick="showPhoto(' + n + ')" onerror="this.remove()">').join('') + '</div>' : '') + '</div>';
}

function stepPhoto(delta) {
    const n = ws.detail ? photos(ws.detail.listing).length : 0;
    if (n > 1) showPhoto((ws.photo + delta + n) % n);
}

// Only the gallery repaints: the whole detail would rebuild its map and scroll.
function showPhoto(n) {
    ws.photo = n;
    const el = document.getElementById('gallery');
    if (el) el.innerHTML = gallery(ws.detail.listing);
}

// ─── Lightbox: the listing's photos, almost full screen ─────
// ←/→ or a swipe browse, Esc or a click beside the photo closes. The
// gallery follows, so closing leaves it on the photo you ended at.

let lb = null;   // { urls, i }

function lightboxOpen() { return !!lb; }

function openLightbox(urls, i) {
    if (!urls.length) return;
    lb = { urls, i: i || 0 };
    let el = document.getElementById('lightbox');
    if (!el) {
        el = document.createElement('div');
        el.id = 'lightbox';
        el.className = 'lightbox';
        el.setAttribute('role', 'dialog');
        el.setAttribute('aria-modal', 'true');
        el.setAttribute('aria-label', 'Photos');
        el.addEventListener('click', e => { if (e.target === el || e.target.classList.contains('lb-stage')) closeLightbox(); });
        let x0 = null;
        el.addEventListener('touchstart', e => { x0 = e.touches[0].clientX; }, { passive: true });
        el.addEventListener('touchend', e => {
            const dx = x0 == null ? 0 : e.changedTouches[0].clientX - x0;
            x0 = null;
            if (Math.abs(dx) > 50) lightboxStep(dx < 0 ? 1 : -1);
        });
        document.body.appendChild(el);
    }
    el.hidden = false;
    paintLightbox();
    el.querySelector('.lb-close').focus();
}

function paintLightbox() {
    const el = document.getElementById('lightbox'), { urls, i } = lb, many = urls.length > 1;
    el.innerHTML = '<div class="lb-top"><span class="lb-count">' + (i + 1) + ' / ' + urls.length + '</span>'
        + '<button class="lb-close" onclick="closeLightbox()" aria-label="Close">×</button></div>'
        + '<div class="lb-stage"><img class="lb-img" alt="Photo ' + (i + 1) + ' of ' + urls.length + '" src="'
        + safeUrl(urls[i]) + '">'
        + (many ? '<button class="lb-nav prev" onclick="lightboxStep(-1)" aria-label="Previous photo">‹</button>'
            + '<button class="lb-nav next" onclick="lightboxStep(1)" aria-label="Next photo">›</button>' : '') + '</div>'
        + (many ? '<div class="lb-strip">' + urls.map((u, n) => '<img loading="lazy" alt="Photo ' + (n + 1) + '"'
            + (n === i ? ' class="on"' : '') + ' src="' + safeUrl(u) + '" onclick="lightboxGo(' + n + ')">').join('')
            + '</div>' : '');
    const on = el.querySelector('.lb-strip .on');
    if (on) on.scrollIntoView({ block: 'nearest', inline: 'center' });
    // The neighbours, so the next step shows at once.
    [i - 1, i + 1].filter(n => n >= 0 && n < urls.length).forEach(n => { new Image().src = urls[n]; });
}

function lightboxGo(n) {
    lb.i = n;
    paintLightbox();
    if (ws && ws.detail) showPhoto(n);
}

function lightboxStep(delta) {
    const n = lb.urls.length;
    if (n > 1) lightboxGo((lb.i + delta + n) % n);
}

function closeLightbox() {
    lb = null;
    const el = document.getElementById('lightbox');
    if (el) {
        el.hidden = true;
        el.innerHTML = '';
    }
}

document.addEventListener('keydown', e => {
    if (!lb) return;
    const keys = { arrowright: () => lightboxStep(1), arrowleft: () => lightboxStep(-1), escape: closeLightbox,
                   home: () => lightboxGo(0), end: () => lightboxGo(lb.urls.length - 1) };
    const run = keys[e.key.toLowerCase()];
    if (run) {
        e.preventDefault();
        e.stopImmediatePropagation();
        run();
    }
}, true);

function stat(label, value, sub, cls) {
    return '<div><div class="eyebrow">' + label + '</div><div class="v ' + (cls || '') + '">' + value + '</div>'
        + (sub ? '<div class="s">' + sub + '</div>' : '') + '</div>';
}

function hero(d) {
    const r = d.row, l = d.listing;
    return '<div class="hero">'
        + stat('Price', esc(money(l.price, l.currency, l.price_period)),
               r.expected_price ? 'market ≈ ' + esc(money(r.expected_price, l.currency)) : '')
        + (r.rank != null ? stat('Rank', num(r.rank, 0), r.rarity_days != null
            ? 'one this good every ' + num(r.rarity_days, 0) + ' days' : '', rankClass(r.rank)) : '')
        + (r.estimated_value != null ? stat('Fair value', esc(money(r.estimated_value, l.currency, l.price_period)),
            r.value_factor != null ? num(r.value_factor, 2) + '× the price' : '') : '')
        + (r.distance_km != null ? stat('Distance', num(r.distance_km, 0) + '<small> km</small>',
            esc([l.postcode, l.place].filter(Boolean).join(' '))) : '')
        + '</div>';
}

// The pinned metrics, right under the price: what this hunt looks at first.
function pins(d) {
    const shown = (d.metrics || []).filter(m => m.pin);
    return shown.length ? '<ul class="pins">' + shown.map(m => '<li><span class="pl">' + esc(m.label) + '</span>'
        + '<b class="' + metricTone(m) + '">' + esc(metricText(m, d.listing)) + '</b>'
        + (m.gate === 'fail' ? ' <span class="pill bad">fails</span>' : '') + '</li>').join('') + '</ul>' : '';
}

const GATE_MARKS = { pass: ['y', '✓'], fail: ['n', '✕'], unknown: ['', '?'] };

// The "why": the verdict, the scores that made the rank, every gate with its
// value, and the judge's own words, from the latest judgement.
function why(d) {
    const r = d.row, h = ws.hunt, j = d.judgements[0];
    const verdict = r.state === 'passed' ? '<b class="good">Passed</b>'
        : r.state === 'new' ? '<b>Not judged yet</b>'
        : '<b class="bad">' + (r.state === 'rejected' ? 'Rejected' : 'Failed') + '</b>'
          + (r.rejected_by ? ' at ' + esc(r.rejected_by) : '') + (r.reject_reason ? ': ' + esc(r.reject_reason) : '');
    const scores = (d.metrics || []).filter(m => m.type === 'score' && m.value != null);
    const gates = (d.metrics || []).filter(m => m.gate && m.type !== 'score');
    const bar = h.threshold;
    return '<div class="card why"><div class="eyebrow">Why</div><p>' + verdict + '</p>'
        + scores.map(m => '<div class="hbar"><span class="hl">' + esc(m.label)
            + ' <small class="muted">×' + num(m.weight, 2) + '</small></span><span class="ht"><i style="width:'
            + Math.max(0, Math.min(100, m.value)) + '%"></i></span><span class="hv">' + num(m.value, 0)
            + '</span></div>').join('')
        + (r.rank != null ? '<p class="muted">Rank ' + num(r.rank, 1)
            + (bar != null ? (r.rank >= bar ? ' reaches ' : ' is below ') + 'the ' + num(bar, 1) + ' needed' : '')
            + (r.percentile != null ? ' · better than ' + Math.round(r.percentile) + '% of the last 90 days' : '')
            + '</p>' : '')
        + gates.map(m => '<div class="qa"><span class="mark ' + GATE_MARKS[m.gate][0] + '">' + GATE_MARKS[m.gate][1]
            + '</span><span><b>' + esc(m.question || m.label) + '</b> '
            + (m.type === 'bool' ? '' : esc(metricText(m, d.listing)) + ' ') + '<span class="muted">'
            + esc(passText(m)) + '</span> ' + esc(m.why || '') + '</span></div>').join('')
        + ((r.pros || []).length || (r.cons || []).length ? '<div class="procon">'
            + (r.pros || []).map(x => '<div class="qa"><span class="mark y">+</span><span>' + esc(x) + '</span></div>').join('')
            + (r.cons || []).map(x => '<div class="qa"><span class="mark n">−</span><span>' + esc(x) + '</span></div>').join('')
            + '</div>' : '')
        + (r.eval_reasoning && r.state !== 'rejected' ? '<p class="prose">' + esc(r.eval_reasoning) + '</p>' : '')
        + (j ? '<p class="hint">Judged ' + relativeTime(j.at) + (j.model ? ' by ' + esc(j.model) : '')
            + (r.confidence != null ? ' · confidence ' + Math.round(r.confidence * 100) + '%' : '') + '</p>' : '')
        + '</div>';
}

// Every metric not pinned, scored or gating (those are above), then the
// hunt's other columns and whatever else the source said.
function facts(d) {
    const r = d.row, a = d.listing.attributes || {}, all = d.metrics || [];
    const metricNames = new Set(all.map(m => m.name));
    const items = all.filter(m => !m.pin && m.type !== 'score' && !m.gate && !IN_HERO.includes(m.name))
        .map(m => [m.label, metricText(m, d.listing), metricTone(m)]);
    items.push(...d.columns.filter(c => !IN_HERO.includes(c.name) && !metricNames.has(c.name)
                                        && !c.name.startsWith('rating_'))
        .map(c => [c.label, c.name in r ? r[c.name] : a[c.name], c]).filter(([, v]) => v != null)
        .map(([label, v, c]) => [label, fmt(c, v, d.listing)]));
    const named = new Set(d.columns.map(c => c.name).concat(HIDDEN_FACTS, [...metricNames]));
    for (const [k, v] of Object.entries(a)) {
        if (named.has(k) || v == null || v === '') continue;
        if (typeof v !== 'object') items.push([humanize(k), String(v)]);
        else if (Array.isArray(v) && v.length && typeof v[0] !== 'object') items.push([humanize(k), v.join(', ')]);
    }
    if (d.listing.address) items.unshift(['Address', d.listing.address]);
    return items.length ? '<div class="facts">' + items.map(([k, v, tone]) =>
        '<div><span class="eyebrow">' + esc(k) + '</span><span class="' + (tone || '') + '">' + esc(v) + '</span></div>')
        .join('') + '</div>' : '';
}

function kv(k, v, cls) {
    return '<div class="kv"><span>' + esc(k) + '</span><b class="' + (cls || '') + '">' + esc(v) + '</b></div>';
}

function flat(obj) {
    return Object.entries(obj || {}).filter(([, v]) => v != null && typeof v !== 'object')
        .map(([k, v]) => [humanize(k).replace(/ db$/, ' (dB)'),
                          typeof v === 'number' && !Number.isInteger(v) ? num(v, 1) : String(v)]);
}

// The location report and the market comparables, whatever the providers
// covering this listing could fill in.
function report(d) {
    const g = d.row.geo_report, m = d.row.market;
    let html = '';
    if (g) {
        html += '<div class="card"><h3>Location</h3>'
            + (g.precision && !['exact', 'address'].includes(g.precision)
                ? '<p class="hint">Known only to the ' + esc(g.precision) + ': figures are for the area.</p>' : '')
            + (g.commutes || []).filter(c => c.minutes != null).map(c => kv(c.label, c.minutes + ' min'
                + (c.mode && c.mode !== 'transit' ? ' ' + c.mode : '') + (c.estimated ? ' (estimated)' : ''),
                c.ok === false ? 'bad' : c.ok ? 'good' : '')).join('')
            + flat(g).filter(([k]) => !['Precision', 'Oev checked'].includes(k)).map(([k, v]) => kv(k, v)).join('')
            + ['building', 'amenities'].filter(k => g[k]).map(k =>
                kv(humanize(k), flat(g[k]).map(([a, b]) => a.toLowerCase() + ' ' + b).join(' · '))).join('')
            + ((g.nearest_stops || [])[0] ? kv('Nearest stop', g.nearest_stops[0].name + ', '
                + g.nearest_stops[0].distance_m + ' m') : '') + '</div>';
    }
    if (m && m.n) {
        html += '<div class="card"><h3>Market</h3>' + kv('Median nearby', num(m.median_per_m2, 0) + ' per m²')
            + (m.own_per_m2 ? kv('This one', num(m.own_per_m2, 0) + ' per m², cheaper than '
                + Math.round((1 - m.percentile) * 100) + '%', m.own_per_m2 <= m.median_per_m2 ? 'good' : 'bad') : '')
            + '<p class="hint">' + m.n + ' comparables within ' + m.radius_km + ' km'
            + (m.n < 3 ? ': weak evidence' : '') + '</p></div>';
    }
    if (d.listing.lat != null) html += '<div class="card"><h3>Map</h3><div id="mini-map" class="mini-map"></div></div>';
    return html ? '<div class="cards2">' + html + '</div>' : '';
}

// Not history(): a global function of that name replaces window.history.
function changes(d) {
    const cur = d.listing.currency;
    const events = d.events.filter(e => e.type !== 'new').map(e => kv(
        (parseUtc(e.at) || new Date()).toLocaleDateString(LOCALE),
        e.type === 'price' ? 'price ' + money((e.detail || {}).from, cur) + ' → '
                             + money((e.detail || {}).to ?? d.listing.price, cur) : e.type)).join('');
    const also = d.also.map(a => '<a class="pill m-' + esc(a.source) + '" href="' + safeUrl(a.url)
        + '" target="_blank" rel="noopener">' + esc(a.source) + ' · ' + esc(money(a.price, a.currency)) + '</a>').join(' ');
    return (events ? '<div class="eyebrow gap">History</div>' + events : '')
        + (also ? '<div class="eyebrow gap">Also listed on</div><div class="fchips">' + also + '</div>' : '');
}

function notes(d) {
    return '<div class="eyebrow gap">Notes</div>' + d.log.filter(x => x.note).map(x =>
        '<div class="note"><span class="muted">' + relativeTime(x.at) + '</span> ' + esc(x.note) + '</div>').join('')
        + '<div class="row"><input type="text" id="note" placeholder="Called, viewing on Tuesday…"'
        + ' onkeydown="if(event.key===\'Enter\')addNote()"><button class="btn sm" onclick="addNote()">Add note</button></div>';
}

function actionsBar() {
    const f = flags(), stage = ws.detail.row.stage || '';
    return '<div class="actions" id="actions">'
        + '<button class="btn ' + (f.shortlisted ? 'tertiary' : 'primary') + '" onclick="act(\''
        + (f.shortlisted ? 'unshortlist' : 'shortlist') + '\')">' + (f.shortlisted ? '★ Unshortlist' : 'Shortlist') + '</button>'
        + (f.shortlisted ? '<select class="stage-pick" aria-label="Stage" onchange="setStage(this.value)">'
            + STAGES.map(([s, l]) => '<option value="' + s + '"' + (s === stage ? ' selected' : '') + '>' + l + '</option>')
                .join('') + '</select>' : '')
        + (f.dismissed ? '<button class="btn tertiary" onclick="act(\'undismiss\')">Undismiss</button>'
           : '<button class="btn danger" onclick="act(\'dismiss\')">Dismiss</button>')
        + (f.unpassed ? '<button class="btn tertiary" onclick="act(\'repass\')">Re-pass</button>'
           : f.passed ? '<button class="btn tertiary" onclick="act(\'unpass\')" title="The model passed this but should '
                        + 'not have. Keeps the listing, removes the pass.">Unpass</button>' : '')
        + '<button class="btn tertiary" onclick="rejudgeOne()">Re-judge</button>'
        + labelButtons()
        + '<span class="keys" id="keys">S shortlist · D dismiss · U unpass · G / M / B label · J / K next · ↵ open</span></div>';
}

// Was it actually wanted? One tap; the latest label wins (analytics).
function labelButtons() {
    const now = ((ws.detail && ws.detail.label) || {}).label;
    return '<span class="label-pick" role="group" aria-label="Was this wanted?">'
        + LABELS.map(([l, text]) => '<button class="btn sm lbl-' + l + (now === l ? ' on' : '') + '"'
            + ' aria-pressed="' + (now === l) + '" onclick="labelItem(\'' + l + '\')" title="'
            + { good: 'Wanted: counts toward precision', maybe: 'Not sure yet', bad: 'Not wanted: a misfire' }[l] + '">'
            + text + '</button>').join('') + '</span>';
}

// Your verdict and why: the label, then reason tags (the hunt's own gates
// first, then any typed before). Shown once a label is given.
function feedback(d) {
    const lab = d.label;
    if (!lab) return '';
    const mine = lab.tags || [];
    const offered = [...new Set((d.tag_suggestions || []).concat(mine))];
    return '<div class="card feedback"><div class="row"><span class="eyebrow">Your label</span>'
        + '<span class="pill ' + LABEL_MARK[lab.label][0] + '">' + LABEL_MARK[lab.label][1] + '</span>'
        + '<span class="muted">' + relativeTime(lab.at) + ' · tag why</span></div>'
        + '<div class="fchips tags">' + offered.map(t => '<button class="chip' + (mine.includes(t) ? ' on' : '') + '"'
            + ' onclick="toggleTag(' + esc(JSON.stringify(t)) + ')">' + esc(humanize(t)) + '</button>').join('')
        + '<input type="text" class="tag-in" placeholder="+ tag" aria-label="Add a tag"'
        + ' onkeydown="if(event.key===\'Enter\')addTag(this.value)"></div></div>';
}

let labelBusy = false;
// Tags carry over to a new label unless given.
async function labelItem(label, tags) {
    if (labelBusy || !ws.detail) return;
    const id = ws.sel, old = ws.detail.label || {};
    labelBusy = true;
    const res = await api('/hunts/' + ws.id + '/items/' + id + '/label', 'POST', { label, tags: tags ?? old.tags ?? [] });
    labelBusy = false;
    if (!ws || !ws.detail || ws.sel !== id) return;
    if (res.error) return say(res.error);
    ws.detail.label = { label: res.label, tags: res.tags || [], at: new Date().toISOString() };
    const row = ws.rows.find(r => r.id === id);
    if (row) row.label = res.label;
    document.querySelector('.label-pick').outerHTML = labelButtons();
    document.getElementById('feedback').innerHTML = feedback(ws.detail);
    refreshRow(id);
    markSelected();
}

function toggleTag(tag) {
    const lab = ws.detail && ws.detail.label;
    if (!lab) return;
    const tags = [...(lab.tags || [])];
    toggleIn(tags, tag);
    labelItem(lab.label, tags);
}

function addTag(text) {
    const tag = text.trim().toLowerCase().replace(/\s+/g, '_'), lab = ws.detail && ws.detail.label;
    if (tag && lab && !(lab.tags || []).includes(tag)) labelItem(lab.label, (lab.tags || []).concat([tag]));
}

// One row repainted in place: the list keeps its scroll and the rest its state.
function refreshRow(id) {
    if (ws.tab === 'shortlist') return renderBoard();
    const row = ws.rows.find(r => r.id === id), el = document.querySelector('.queue-list [data-id="' + id + '"]');
    if (row && el) el.outerHTML = rowHtml(row);
}

function say(text) {
    const el = document.getElementById('keys');
    if (el) el.textContent = text;
}

function step(delta) {
    const i = ws.rows.findIndex(r => r.id === ws.sel);
    const next = ws.rows[Math.min(Math.max(i + delta, 0), ws.rows.length - 1)];
    if (next) selectItem(next.id);
}

// ─── Triage ────────────────────────────────────────────────

const ACTIONS = {
    shortlist: { shortlisted: true }, unshortlist: { shortlisted: false }, dismiss: { dismissed: true },
    undismiss: { dismissed: false }, unpass: { unpassed: true }, repass: { unpassed: false },
};

function showing() { return ws.tab === 'shortlist' ? ['shortlisted'] : ws.f.show; }

// Does a row still belong in what is shown after triage or a label? Only
// what those change is re-checked; the server already filtered the rest.
function belongs(r) {
    const show = showing(), labels = ws.tab === 'shortlist' ? [] : ws.f.label || [];
    if (r.dismissed && !show.includes('dismissed')) return false;
    if (labels.length && !labels.includes(r.label || 'unrated')) return false;
    return show.some(s => s === 'passed' ? r.state === 'passed' : s === 'shortlisted' ? r.shortlisted
        : s === 'unpassed' ? r.unpassed : s === 'failed' ? r.state === 'failed' && !r.unpassed
        : s === 'dismissed' ? r.dismissed : true);
}

// What triage changed, into the listing's row and the open detail.
function applyTriage(id, res) {
    const row = ws.rows.find(r => r.id === id);
    if (row) Object.assign(row, { shortlisted: res.shortlisted, dismissed: res.dismissed, unpassed: res.unpassed,
                                  state: res.state, stage: res.stage });
    if (ws.detail && ws.detail.listing.id === id) {
        const d = ws.detail.row, now = new Date().toISOString();
        Object.assign(d, { state: res.state, stage: res.stage,
                           shortlisted_at: res.shortlisted ? d.shortlisted_at || now : null,
                           dismissed_at: res.dismissed ? d.dismissed_at || now : null,
                           unpassed_at: res.unpassed ? d.unpassed_at || now : null });
        document.getElementById('actions').outerHTML = actionsBar();
    }
    refreshRow(id);
    markSelected();
    if (ws.tab === 'map') loadPoints();
}

// The listing stays selected and in its place, dimmed when it no longer fits
// the view, so it can still be changed; it leaves once you select another.
let triageBusy = false;
async function act(action) {
    if (triageBusy || !ws.detail) return;
    const id = ws.sel;
    triageBusy = true;
    document.querySelectorAll('#actions .btn').forEach(b => (b.disabled = true));
    const res = await api('/listings/' + id + '/triage?hunt_id=' + ws.id, 'POST', ACTIONS[action]);
    triageBusy = false;
    document.querySelectorAll('#actions .btn').forEach(b => (b.disabled = false));
    if (!ws) return;
    if (res.error) return say(res.error);
    applyTriage(id, res);
    const row = ws.rows.find(r => r.id === id);
    say({ shortlist: 'Shortlisted.', unshortlist: 'Off the shortlist.', dismiss: 'Dismissed.', undismiss: 'Back in.',
          unpass: 'Unpassed.', repass: 'Passed again.' }[action]
        + (row && !belongs(row) ? ' It leaves this view when you select another.' : ''));
}

async function setStage(stage, id) {
    id = id ?? ws.sel;
    const res = await api('/listings/' + id + '/triage?hunt_id=' + ws.id, 'POST', { stage });
    if (res.error) return say(res.error);
    applyTriage(id, res);
}

async function rejudgeOne() {
    const res = await api('/hunts/' + ws.id + '/items/' + ws.sel + '/rejudge', 'POST');
    document.getElementById('keys').textContent = res.error || 'Queued: judged again in a minute.';
}

async function addNote() {
    const note = document.getElementById('note').value.trim();
    if (!note) return;
    await api('/listings/' + ws.sel + '/triage?hunt_id=' + ws.id, 'POST', { note });
    selectItem(ws.sel);
}

document.addEventListener('keydown', e => {
    if (!ws || !ws.detail || !['inbox', 'map', 'shortlist'].includes(ws.tab) || lightboxOpen()) return;
    if (/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName) || e.metaKey || e.ctrlKey || e.altKey) return;
    const f = flags(), url = safeUrl(ws.detail.listing.url);
    const keys = {
        j: () => step(1), k: () => step(-1),
        s: () => act(f.shortlisted ? 'unshortlist' : 'shortlist'),
        d: () => act(f.dismissed ? 'undismiss' : 'dismiss'),
        g: () => labelItem('good'), m: () => labelItem('maybe'), b: () => labelItem('bad'),
        u: () => (f.unpassed || f.passed) && act(f.unpassed ? 'repass' : 'unpass'),
        arrowright: () => stepPhoto(1), arrowleft: () => stepPhoto(-1),
        enter: () => url && window.open(url.replace(/&amp;/g, '&'), '_blank', 'noopener'),
    };
    const run = keys[e.key.toLowerCase()];
    if (run) { e.preventDefault(); run(); }
});

// On a phone: swipe the detail right to shortlist, left to dismiss.
function attachSwipe(el) {
    let x0 = null, y0 = 0;
    el.addEventListener('touchstart', e => { x0 = e.touches[0].clientX; y0 = e.touches[0].clientY; }, { passive: true });
    el.addEventListener('touchend', e => {
        if (x0 == null || !ws || !ws.detail || e.target.closest('.gallery, .map, input, select, .lightbox')) return;
        const dx = e.changedTouches[0].clientX - x0, dy = e.changedTouches[0].clientY - y0;
        x0 = null;
        if (Math.abs(dx) < 90 || Math.abs(dy) > 60) return;
        if (dx < 0) act(flags().dismissed ? 'undismiss' : 'dismiss');
        else if (!flags().shortlisted) act('shortlist');
    });
}

// ─── Shortlist board ───────────────────────────────────────

async function loadBoard() {
    const id = ws.id, data = await api('/hunts/' + id + '/items?show=shortlisted&limit=500');
    if (!ws || ws.id !== id || data.error) return;
    Object.assign(ws, { rows: data.rows, total: data.total, columns: data.columns, display: data.display });
    renderBoard();
}

function renderBoard() {
    const el = document.getElementById('board');
    if (!el) return;
    if (!ws.rows.length) {
        el.innerHTML = '<div class="empty">Nothing shortlisted yet: press S on a listing in the Inbox.</div>';
        return;
    }
    el.innerHTML = STAGES.map(([stage, label]) => {
        const cards = ws.rows.filter(r => (r.stage || '') === stage);
        return '<div class="lane" data-stage="' + stage + '" ondragover="laneOver(event)" ondragleave="laneLeave(event)"'
            + ' ondrop="laneDrop(event)"><div class="eyebrow">' + label + ' · ' + cards.length + '</div>' + cards.map(r => {
            const mark = LABEL_MARK[r.label];
            return '<div class="item bcard' + (r.id === ws.sel ? ' on' : '') + (belongs(r) ? '' : ' leaving') + '"'
                + ' data-id="' + r.id + '" draggable="true" ondragstart="cardDrag(event, ' + r.id + ')"'
                + ' onclick="selectItem(' + r.id + ')">' + thumbHtml(r.image) + '<div class="d-body">'
                + '<div class="d-title">' + esc(r.title) + '</div><div class="muted">'
                + esc(money(r.price, r.currency, r.price_period))
                + (r.rank != null ? ' · rank <span class="' + rankClass(r.rank) + '">' + num(r.rank, 0) + '</span>' : '')
                + '</div>' + (mark ? '<span class="pill ' + mark[0] + '">' + mark[1] + '</span>' : '')
                + '<select onclick="event.stopPropagation()" onchange="setStage(this.value, ' + r.id + ')" aria-label="Stage">'
                + STAGES.map(([s, l]) => '<option value="' + s + '"' + (s === stage ? ' selected' : '') + '>' + l + '</option>')
                    .join('') + '</select></div></div>';
        }).join('') + '</div>';
    }).join('');
}

// Drag a card onto another lane to move it there (its select does the same).
function cardDrag(e, id) {
    e.dataTransfer.setData('text/plain', String(id));
    e.dataTransfer.effectAllowed = 'move';
}

function laneOver(e) {
    e.preventDefault();
    e.currentTarget.classList.add('drop');
}

function laneLeave(e) {
    if (!e.currentTarget.contains(e.relatedTarget)) e.currentTarget.classList.remove('drop');
}

function laneDrop(e) {
    e.preventDefault();
    const lane = e.currentTarget, id = +e.dataTransfer.getData('text/plain');
    lane.classList.remove('drop');
    const row = ws.rows.find(r => r.id === id);
    if (row && (row.stage || '') !== lane.dataset.stage) setStage(lane.dataset.stage, id);
}
