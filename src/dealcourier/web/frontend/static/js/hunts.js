// Hunts: one row per hunt, and a detail view with Health / Terms / Settings.
//
// The diagnosis on each row is the point of this screen. It was already being
// computed, but it lived behind a tab and a dropdown, so the one sentence that
// says what to do about a hunt was the hardest thing in the app to reach.

let openHuntId = null;
let huntTab = 'health';
let huntDraft = null;

// Drafting a hunt takes upwards of a minute and a half, so it gets a
// placeholder row from the moment it starts -- the previous version did the
// whole thing behind a silent fetch, which was indistinguishable from the
// button doing nothing. `draftJobs` itself lives in rail.js with the rest of
// the shared state.
let draftPollTimer = null;
let freshHuntIds = [];

// ─── List ──────────────────────────────────────────────────

function renderHuntList() {
    openHuntId = null;
    const el = document.getElementById('hunts-root');

    el.innerHTML =
        '<div class="screen-head">'
        + '<h1 class="screen-title">Hunts</h1>'
        + '<span class="muted">' + huntsCache.length + ' configured · '
        + huntsCache.filter(h => h.enabled).length + ' enabled'
        + (drafting() ? ' · ' + drafting() + ' drafting' : '') + '</span>'
        + '<div class="right">'
        + '<button class="btn ai" onclick="describeHunt()">Describe a hunt</button>'
        + '<button class="btn primary" onclick="newHunt()">New hunt</button>'
        + '</div></div>'
        + huntHeader()
        + '<div class="scroller">'
        + draftRows()
        + (huntsCache.length ? huntRows()
            : draftJobs.length ? '' : '<div class="empty">No hunts yet.</div>')
        + '</div>';
}

function drafting() {
    return draftJobs.filter(j => j.status === 'running').length;
}

// The columns were unlabelled, so six numbers per row meant nothing. Widths
// are shared with huntRows() below -- they have to stay in step.
const HUNT_COLS = [
    ['New', 46, 'Listings the last scrape found'],
    ['Relevant', 62, 'Judged the right product'],
    ['Passed', 54, 'Cleared this hunt\'s thresholds'],
    ['Terms', 60, 'Search terms with a score'],
    ['Factor', 54, 'Median value factor'],
    ['Last run', 82, ''],
];

function huntHeader() {
    return '<div class="hunt-row head">'
        + '<span style="flex:0 0 32px"></span>'
        + '<span class="eyebrow" style="flex:1;min-width:0">Hunt</span>'
        + '<span class="eyebrow" style="flex:0 0 132px">Marketplaces</span>'
        + HUNT_COLS.map(([label, width, title]) =>
            '<span class="eyebrow hcol" style="flex:0 0 ' + width + 'px"'
            + (title ? ' title="' + esc(title) + '"' : '') + '>'
            + esc(label) + '</span>').join('')
        + '</div>';
}

// A draft in flight, laid out on the same grid as a real hunt so it reads as
// the row it is about to become rather than as a banner bolted on top.
function draftRows() {
    return draftJobs.map(j => {
        const failed = j.status === 'error';
        return '<div class="hunt-row draft' + (failed ? ' failed' : '') + '">'
            + '<span class="draft-mark">'
            + (failed ? '<i class="dot bad"></i>' : '<span class="spinner"></span>')
            + '</span>'
            + '<div style="flex:1;min-width:0">'
            + '<div class="hunt-name">' + esc(j.request) + '</div>'
            + '<div class="diag ' + (failed ? 'bad' : 'idle') + '">'
            + (failed ? esc(j.error)
                : 'Choosing thresholds and writing the valuation notes — this '
                  + 'takes a couple of minutes.')
            + '</div></div>'
            + (failed
                ? '<button class="btn sm" onclick="retryDraft(\'' + j.id + '\')">Retry</button>'
                  + '<button class="btn sm" onclick="dismissDraft(\'' + j.id + '\')">Dismiss</button>'
                : '<div class="hcol">' + esc(clock(j.elapsed_seconds || 0)) + '</div>')
            + '</div>';
    }).join('');
}

function huntRows() {
    return huntsCache.map(h =>
        '<div class="hunt-row' + (h.enabled ? '' : ' off')
        + (freshHuntIds.indexOf(h.id) !== -1 ? ' fresh' : '')
        + '" onclick="openHunt(' + h.id + ')">'
        // The toggle lives in the list, not in hunt settings: enabling and
        // disabling is something you do while comparing hunts, not while
        // editing one.
        + '<button class="toggle dense' + (h.enabled ? ' on' : '') + '" role="switch"'
        + ' aria-checked="' + h.enabled + '" aria-label="Enable ' + esc(h.name) + '"'
        + ' onclick="event.stopPropagation();toggleHuntEnabled(' + h.id + ',' + !h.enabled + ')">'
        + '</button>'
        + '<div style="flex:1;min-width:0">'
        + '<div class="hunt-name">' + esc(h.name)
        + (h.kind === 'property' ? ' <span class="pill kind">home</span>' : '') + '</div>'
        + '<div class="diag ' + esc(h.diagnosis.severity) + '">' + esc(h.diagnosis.text) + '</div>'
        + '</div>'
        + '<div style="flex:0 0 132px;display:flex;gap:5px;flex-wrap:wrap">'
        + (h.marketplaces || []).map(m =>
            '<span class="pill m-' + esc(m) + '">' + esc(m) + '</span>').join('')
        + '</div>'
        + '<div class="hcol new' + (h.new ? ' any' : '') + '" style="flex:0 0 46px"'
        + ' title="Found by the last scrape">' + (h.new || '—') + '</div>'
        + '<div class="hcol" style="flex:0 0 62px">' + h.relevant + '</div>'
        + '<div class="hcol" style="flex:0 0 54px">' + h.passed + '</div>'
        + '<div class="hcol" style="flex:0 0 60px"'
        + (h.kind === 'property' ? ' title="Home hunts search by place, not by term">—' : '>' + h.terms)
        + '</div>'
        + '<div class="hcol" style="flex:0 0 54px">'
        + (h.median_factor != null ? h.median_factor + 'x' : '—') + '</div>'
        + '<div class="hcol" style="flex:0 0 82px">'
        + esc(h.last_run ? relativeTime(h.last_run) : 'never') + '</div>'
        + '</div>').join('');
}

async function toggleHuntEnabled(id, enabled) {
    // Optimistic: the row responds immediately and rolls back if the write
    // fails, because a toggle that waits on a round trip feels broken.
    const hunt = huntsCache.find(h => h.id === id);
    const previous = hunt.enabled;
    hunt.enabled = enabled;
    renderHuntList();
    renderRailHunts();

    const res = await fetch(API + '/api/search-items/' + id, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
    });
    if (!res.ok) {
        hunt.enabled = previous;
        renderHuntList();
        renderRailHunts();
    }
}

// ─── Detail ────────────────────────────────────────────────

// Entering a hunt from the list lands on Health. Reloading it in place names
// the tab it should stay on, and keeps the scroll position too: you were
// looking at the field you just changed.
async function openHunt(id, tab) {
    openHuntId = id;
    huntTab = tab || 'health';
    const items = await (await fetch(API + '/api/search-items')).json();
    huntDraft = items.find(i => i.id === id);
    if (huntDraft && huntDraft.kind === 'property' && huntTab === 'terms') huntTab = 'health';
    renderHuntDetail(!tab);
}

// `resetScroll` for a change of subject -- a different tab, a different hunt.
// Everything else keeps your place: this rebuilds the scroller along with the
// rest of the screen, so without it a repaint reads as being thrown to the top.
function renderHuntDetail(resetScroll) {
    const hunt = huntsCache.find(h => h.id === openHuntId);
    if (!hunt || !huntDraft) return;
    const el = document.getElementById('hunts-root');
    const previous = document.getElementById('hunt-tab-body');
    const scrollTop = resetScroll || !previous ? 0 : previous.scrollTop;

    el.innerHTML =
        '<div class="screen-head" style="flex-wrap:wrap">'
        + '<div><div class="eyebrow" style="cursor:pointer" onclick="renderHuntList()">'
        + 'Hunts / ' + esc(hunt.name) + '</div>'
        + '<h2 class="detail-title" style="margin-top:3px">' + esc(hunt.name) + '</h2></div>'
        + '<div class="right"><button class="btn" onclick="runHuntNow()">Run now</button></div>'
        + '</div>'
        + '<div class="tabs">'
        // Home hunts have no term pool, so no Terms tab.
        + (huntDraft.kind === 'property' ? ['health', 'settings'] : ['health', 'terms', 'settings']).map(t =>
            '<button class="tab' + (huntTab === t ? ' on' : '') + '"'
            + ' onclick="setHuntTab(\'' + t + '\')">'
            + t.charAt(0).toUpperCase() + t.slice(1) + '</button>').join('')
        + '</div>'
        + '<div class="scroller" id="hunt-tab-body" style="padding:18px 28px 28px"></div>'
        + (huntTab === 'settings' ? saveBar() : '');

    if (huntTab === 'health') renderHealth();
    else if (huntTab === 'terms') renderTerms();
    else renderHuntSettings();

    // Only Settings paints synchronously; the other two fill in after their
    // fetch, by which point there is nothing left to restore to.
    const body = document.getElementById('hunt-tab-body');
    if (body && scrollTop) body.scrollTop = scrollTop;
}

function setHuntTab(tab) { huntTab = tab; renderHuntDetail(true); }

async function runHuntNow() {
    await fetch(API + '/api/scheduler/trigger', { method: 'POST' });
}

// ─── Health ────────────────────────────────────────────────

async function renderHealth() {
    const body = document.getElementById('hunt-tab-body');
    body.innerHTML = '<div class="muted"><span class="spinner"></span> Loading…</div>';

    const [analytics, daily] = await Promise.all([
        (await fetch(API + '/api/analytics/' + openHuntId)).json(),
        (await fetch(API + '/api/hunts/' + openHuntId + '/daily?days=14')).json(),
    ]);
    const hunt = huntsCache.find(h => h.id === openHuntId);
    const t = analytics.totals, r = analytics.rates;

    // Reading order is deliberate: what to do, then the chart that proves it,
    // then the supporting numbers.
    body.innerHTML =
        '<div class="callout ' + esc(hunt.diagnosis.severity) + '">'
        + '<h4>' + esc(hunt.diagnosis.text) + '</h4>'
        + '<p>' + esc(healthAdvice(analytics)) + '</p></div>'

        // Reading order is deliberate: what to do, the chart that proves it,
        // then the supporting evidence.
        + '<div class="grid" style="grid-template-columns:1.85fr 1fr;margin-top:16px">'
        + '<div class="card"><div class="eyebrow">New listings per day</div>'
        + dailyBars(daily.days || []) + '</div>'
        + '<div class="card">'
        + statLine('New last scrape', hunt.new)
        + statLine('New this week', hunt.new_this_week)
        + statLine('Right product', pct(r.relevance), 'm-tutti',
                   t.relevant + ' of ' + t.judged + ' judged')
        + statLine('Pass rate', pct(r.pass_of_relevant), 'm-tutti',
                   t.relevant_and_passed + ' of ' + t.relevant)
        + statLine('Near misses', t.relevant_not_passed, 'm-anibis',
                   'right product, missed the bar')
        + statLine('Median price', money(analytics.quality.median_price))
        + '</div></div>'

        + '<div class="grid" style="grid-template-columns:1.15fr 1fr;margin-top:14px">'
        + '<div class="card"><div class="eyebrow">Funnel · all time</div>'
        + funnelBars(analytics.funnel || [])
        + (t.unjudged
            ? '<p class="hint" style="margin-top:10px">' + t.unjudged + ' listings '
              + 'reached the model before relevance was recorded, so they stop at '
              + '"reached the model" and every rate above is measured on the rest.</p>'
            : '')
        + '</div>'
        + '<div class="card"><div class="eyebrow">Marketplace yield</div>'
        + (analytics.platforms || []).map(p =>
            '<div class="mrow" style="margin-top:10px">'
            + '<span class="mname m-' + esc(p.platform) + '">' + esc(p.platform) + '</span>'
            + '<span class="track" style="height:5px"><i style="width:'
            + Math.round((p.relevance_rate || 0) * 100) + '%"></i></span>'
            + '<span class="mcount">' + pct(p.relevance_rate) + '</span></div>'
            + '<div class="hint" style="margin:2px 0 0 74px">'
            + (p.listings - p.prefiltered) + ' judged · ' + p.passed + ' passed'
            + '</div>').join('')
        + '</div></div>'

        + '<div class="grid" style="grid-template-columns:1fr 1fr 1fr;margin-top:14px">'
        + '<div class="card"><div class="eyebrow">Value factor spread</div>'
        + histogram(analytics.value_factor_hist, huntDraft.min_value_factor,
                    'Below the bar is periwinkle, cleared is mint.')
        + '</div>'
        + '<div class="card"><div class="eyebrow">Model confidence</div>'
        + histogram(analytics.confidence_hist, null,
                    'Bunched at the bottom means the valuation notes are too thin.')
        + '</div>'
        + '<div class="card"><div class="eyebrow">Distance</div>'
        + histogram(analytics.distance_hist, null,
                    huntDraft.max_distance_km
                        ? 'Anything beyond ' + Math.round(huntDraft.max_distance_km)
                          + ' km is rejected before the model sees it.'
                        : 'No distance limit on this hunt.')
        + '</div></div>';
}

function money(value) {
    return value == null ? '—' : Math.round(value) + ' CHF';
}

// A horizontal histogram. `threshold` colours the buckets that clear the
// hunt's bar, which is the only thing that makes the value-factor spread
// readable at a glance -- otherwise it is just a shape.
function histogram(buckets, threshold, note) {
    if (!buckets || !buckets.length || !buckets.some(b => b.count > 0)) {
        return '<div class="chart-empty">Nothing evaluated yet.</div>';
    }
    const max = Math.max(...buckets.map(b => b.count), 1);
    return '<div style="margin-top:10px">' + buckets.map(b => {
        const clears = threshold != null && b.low >= threshold;
        return '<div class="hbar">'
            + '<span class="hl">' + esc(b.label) + '</span>'
            + '<span class="ht"><i style="width:' + Math.round(b.count / max * 100) + '%;'
            + 'background:' + (clears ? 'var(--mint)' : 'var(--peri)') + '"></i></span>'
            + '<span class="hv">' + b.count + '</span></div>';
    }).join('') + '</div>'
    + (note ? '<div class="hint" style="margin-top:8px">' + esc(note) + '</div>' : '');
}

function healthAdvice(a) {
    const t = a.totals;
    if (!t.judged) return 'Nothing has been evaluated for this hunt yet.';
    if (a.rates.relevance != null && a.rates.relevance < 0.3) {
        return 'Most evaluated listings are the wrong product, so the search terms '
             + 'are what to fix — not the thresholds.';
    }
    if (t.relevant_not_passed > Math.max(t.passed * 3, 10)) {
        return t.relevant_not_passed + ' listings were the right product but missed '
             + 'the thresholds. Loosening the value factor is the cheapest change.';
    }
    return 'Terms and thresholds are in balance. Nothing to do.';
}

function statLine(label, value, cls, hint) {
    return '<div class="stat"><div class="eyebrow">' + esc(label) + '</div>'
        + '<div class="v ' + (cls || '') + '">' + esc(String(value ?? '—')) + '</div>'
        + (hint ? '<div class="hint">' + esc(hint) + '</div>' : '') + '</div>';
}

function dailyBars(days) {
    if (!days.length) return '<div class="chart-empty">No listings yet.</div>';
    const max = Math.max(1, ...days.map(d => d.scraped));
    return '<div class="bars" style="margin-top:10px">' + days.map(d =>
        '<div class="col" title="' + esc(d.day) + ': ' + d.scraped + ' scraped, '
        + d.passed + ' passed">'
        + '<i class="total" style="height:' + Math.round((d.scraped - d.passed) / max * 156) + 'px"></i>'
        + '<i class="part" style="height:' + Math.round(d.passed / max * 156) + 'px"></i>'
        + '</div>').join('') + '</div>'
        + '<div class="bardays">' + days.map(d =>
            '<span>' + Number(d.day.slice(8)) + '</span>').join('') + '</div>'
        + '<div class="chart-legend"><span><i style="background:var(--peri)"></i>Scraped</span>'
        + '<span><i style="background:var(--mint)"></i>Passed</span></div>';
}

function funnelBars(steps) {
    if (!steps.length) return '<div class="chart-empty">No data.</div>';
    const max = Math.max(1, ...steps.map(s => s.value));
    const colours = ['var(--edge)', 'var(--faint)', 'var(--peri)', 'var(--peri)',
                     'var(--mint)', 'var(--mint)'];
    return '<div style="margin-top:10px">' + steps.map((s, i) =>
        '<div class="funnel-row"><span class="fl">' + esc(s.label) + '</span>'
        + '<span class="fb" style="width:' + Math.max(2, s.value / max * 100) + '%;'
        + 'background:' + colours[Math.min(i, colours.length - 1)] + '"></span>'
        + '<span class="fv">' + s.value + '</span></div>').join('') + '</div>';
}

// ─── Terms ─────────────────────────────────────────────────

async function renderTerms() {
    const body = document.getElementById('hunt-tab-body');
    const data = await (await fetch(API + '/api/search-items/' + openHuntId + '/terms')).json();
    const all = Object.entries(data.platforms || {}).flatMap(([m, rows]) =>
        rows.map(r => ({ ...r, market: m })));
    const proven = all.filter(t => t.proven).length;

    body.innerHTML =
        '<div class="row" style="margin-bottom:12px">'
        + '<span class="muted">' + data.pool_size + ' pooled · '
        + '<b class="m-tutti">' + proven + ' proven</b> · '
        + (all.length - proven) + ' untested · ' + data.unqueried.length + ' never queried</span>'
        + '<span style="margin-left:auto"></span>'
        + '<button class="btn sm ai" onclick="regenerateTerms()">Regenerate terms</button>'
        + '</div>'
        + (all.length
            ? '<div class="card" style="padding:0"><table><thead><tr>'
              + '<th>Term</th><th>Market</th><th class="num">Queries</th>'
              + '<th class="num">Relevant</th><th class="num">Found</th>'
              + '<th class="num">Score</th></tr></thead><tbody>'
              + all.sort((a, b) => b.score - a.score).map(t =>
                  '<tr><td>' + esc(t.term) + '</td>'
                  + '<td class="m-' + esc(t.market) + '">' + esc(t.market) + '</td>'
                  + '<td class="num">' + t.observations + '</td>'
                  + '<td class="num">' + t.relevant + '</td>'
                  + '<td class="num">' + t.commits + '</td>'
                  + '<td class="num" style="font-weight:700;color:' + scoreColour(t) + '">'
                  + (t.proven ? t.score.toFixed(2) : 'untested') + '</td></tr>').join('')
              + '</tbody></table></div>'
            : '<div class="empty">No terms scored yet.</div>');
}

function scoreColour(t) {
    if (!t.proven) return 'var(--dim)';
    if (t.score >= 1) return 'var(--mint)';
    if (t.score >= 0.3) return 'var(--peri)';
    if (t.score > 0) return 'var(--lilac)';
    return 'var(--rose)';
}

async function regenerateTerms() {
    await fetch(API + '/api/search-items/' + openHuntId + '/regenerate-terms', { method: 'POST' });
    renderTerms();
}

// ─── Settings ──────────────────────────────────────────────

function field(label, key, type, hint) {
    const value = huntDraft[key];
    // The webhook is write-only and goes to its own endpoint, so it commits on
    // blur rather than as you type.
    const handler = type === 'password'
        ? ' onchange="huntWebhookCommitted(this)"'
        : ' oninput="markDirtyField(\'' + key + '\', this.value, \'' + type + '\')"'
          + ' onchange="markDirtyField(\'' + key + '\', this.value, \'' + type + '\')"';
    return '<div class="field"><label for="h-' + key + '">' + esc(label) + '</label>'
        + '<input id="h-' + key + '" type="' + type + '"'
        + (type === 'number' ? ' step="any"' : '')
        + (type === 'password' ? ' autocomplete="off"' : '')
        + ' value="' + esc(type === 'password' || value == null ? '' : String(value)) + '"'
        + handler + '>'
        + (hint ? '<div class="hint">' + esc(hint) + '</div>' : '') + '</div>';
}

const SLIDER_FORMAT = {};

function dragSlider(key, value) {
    const readout = document.getElementById('hv-' + key);
    const format = SLIDER_FORMAT[key];
    if (readout && format) readout.textContent = format(Number(value));
}

function slider(label, key, min, max, step, format, fallback) {
    SLIDER_FORMAT[key] = format;
    const value = huntDraft[key] == null ? fallback : huntDraft[key];
    // Stretch the track to cover whatever is actually stored. Without this a
    // value outside the designed range is silently clamped the moment the
    // slider renders, and saving writes the clamped number back -- a hunt with
    // min_value_factor 0.2 would have had its bar raised to 1.0 just by
    // opening this tab.
    min = Math.min(min, value);
    max = Math.max(max, value);
    return '<div class="slider-row"><label for="h-' + key + '">' + esc(label) + '</label>'
        + '<input id="h-' + key + '" type="range" min="' + min + '" max="' + max + '"'
        + ' step="' + step + '" value="' + value + '"'
        // input updates the readout only; change commits and re-renders. A
        // re-render mid-drag destroys the element the pointer is captured by.
        + ' oninput="dragSlider(\'' + key + '\', this.value)"'
        + ' onchange="markDirty(\'' + key + '\', this.value, \'number\')">'
        + '<span class="val" id="hv-' + key + '">' + esc(format(value)) + '</span>'
        + (huntDraft[key] == null ? '<span class="pill">inherited</span>' : '')
        + '</div>';
}


function textarea(label, key, hint, minHeight) {
    return '<div class="field"><label for="h-' + key + '">' + esc(label) + '</label>'
        + '<textarea id="h-' + key + '"'
        + (minHeight ? ' style="min-height:' + minHeight + 'px"' : '')
        + ' oninput="markDirtyQuiet(\'' + key + '\', this.value)">'
        + esc(huntDraft[key] || '') + '</textarea>'
        + (hint ? '<div class="hint">' + esc(hint) + '</div>' : '') + '</div>';
}

function toggleRow(label, key, hint) {
    const on = !!huntDraft[key];
    return '<div class="row" style="margin-top:10px;align-items:flex-start">'
        + '<button class="toggle dense' + (on ? ' on' : '') + '" role="switch"'
        + ' aria-checked="' + on + '" aria-label="' + esc(label) + '"'
        + ' onclick="toggleHuntFlag(\'' + key + '\', this)"></button>'
        + '<div><div>' + esc(label) + '</div>'
        + (hint ? '<div class="hint">' + esc(hint) + '</div>' : '') + '</div></div>';
}

function toggleHuntFlag(key, button) {
    huntDraft[key] = !huntDraft[key];
    setToggle(button, huntDraft[key]);
    pushHunt(key);
}

// Filter questions are stored as a plain list of strings, so editing one is
// editing an array element. Each row carries its index rather than its text --
// the text is what changes.
function filterQuestions() {
    const questions = huntDraft.custom_filters || [];
    if (!questions.length) {
        return '<p class="muted">No filter questions. The model will judge on '
            + 'category and price alone.</p>'
            + '<button class="btn sm" style="margin-top:10px" '
            + 'onclick="addFilterQuestion()">Add question</button>';
    }
    return questions.map((q, i) =>
        '<div class="qrow">'
        + '<textarea id="h-filter-' + i + '" rows="2"'
        + ' oninput="editFilterQuestion(' + i + ', this.value)">' + esc(q) + '</textarea>'
        + '<button class="btn sm danger" onclick="removeFilterQuestion(' + i + ')"'
        + ' aria-label="Remove question">Remove</button>'
        + '</div>').join('')
        + '<button class="btn sm" style="margin-top:10px" '
        + 'onclick="addFilterQuestion()">Add question</button>';
}

function currentQuestions() {
    return (huntDraft.custom_filters || []).slice();
}

function setQuestions(list, rerender) {
    huntDraft.custom_filters = list;
    // Adding or removing one is the only change here that needs new markup, and
    // it needs it for this card alone -- repainting the screen for it scrolled
    // the tab back to the top.
    const host = rerender && document.getElementById('filter-questions');
    if (host) host.innerHTML = filterQuestions();
    // Adding or removing is a click, so it writes at once; typing debounces.
    pushHunt('custom_filters', rerender ? 0 : 600);
}

function editFilterQuestion(index, value) {
    // Typed into, so no re-render -- that would move the caret to the end on
    // every keystroke.
    const list = currentQuestions();
    list[index] = value;
    setQuestions(list, false);
}

function addFilterQuestion() { setQuestions(currentQuestions().concat(['']), true); }

function removeFilterQuestion(index) {
    const list = currentQuestions();
    list.splice(index, 1);
    setQuestions(list, true);
}

// Textareas must not re-render on every keystroke either.
function markDirtyQuiet(key, value) {
    huntDraft[key] = value === '' ? null : value;
    pushHunt(key, 600);
}

function renderHuntSettings() {
    if (huntDraft.kind === 'property') return renderPropertySettings();
    const body = document.getElementById('hunt-tab-body');
    body.innerHTML =
        '<div class="card" style="border-color:var(--edge-2)">'
        + '<div class="eyebrow" style="color:var(--lilac)">Edit with AI</div>'
        + '<div class="row" style="margin-top:9px">'
        + '<input class="round" id="h-ai" placeholder="Also catch Elna and Husqvarna, '
        + 'raise the ceiling to 400." style="flex:1">'
        + '<button class="btn primary" style="background:var(--lilac)" '
        + 'onclick="alert(\'The propose endpoint is not built yet.\')">Propose</button>'
        + '</div></div>'

        + '<div class="card" style="margin-top:14px"><h3>Definition</h3>'
        + '<div class="fields">'
        + field('Name', 'name', 'text')
        + field('Notify channel', 'discord_webhook_url_display', 'password',
                'Leave blank to use the global webhook.')
        + '</div>'
        + textarea('What counts as the right product', 'eval_hint',
                   'Tells the evaluator how to price this category and what to '
                   + 'treat as the right kind of item.')
        + textarea('Valuation notes', 'knowledge_base',
                   'Long-form reference the model reads before every listing: '
                   + 'brands, model lineups, typical used prices, red flags.', 140)
        + '</div>'

        + '<div class="card" style="margin-top:14px"><h3>Search terms</h3>'
        + '<p class="hint" style="margin-bottom:12px">These describe what to '
        + 'generate, not the terms themselves. The pool is generated once and '
        + 'then scored — see the Terms tab.</p>'
        + textarea('Specific terms — what to generate', 'search_terms_specific_prompt',
                   'Brand and model level. "De\'Longhi Pinguino PAC EL, Olimpia '
                   + 'Splendid Dolceclima…"')
        + textarea('General terms — what to generate', 'search_terms_general_prompt',
                   'Category level. "mobiles Klimagerät, climatiseur mobile…"')
        + '<div class="fields">'
        + field('How many specific terms', 'search_terms_specific_count', 'number')
        + field('How many general terms', 'search_terms_general_count', 'number')
        + '</div></div>'

        + '<div class="card" style="margin-top:14px"><h3>Filter questions</h3>'
        + '<p class="hint" style="margin-bottom:12px">Yes/no questions the model '
        + 'answers for every listing. Phrase each so that <b>yes means keep it</b>. '
        + 'All of them must pass.</p>'
        + '<div id="filter-questions">' + filterQuestions() + '</div>'
        + '</div>'

        + '<div class="card" style="margin-top:14px"><h3>What to include</h3>'
        + toggleRow('Auctions', 'include_auctions',
                    'Listings that are both an auction and a buy-now always count '
                    + 'as buyable, so they survive either way.')
        + toggleRow('Free listings', 'include_free',
                    'Giveaways and \'zu verschenken\'. Usually noise.')
        + '</div>'

        + '<div class="card" style="margin-top:14px"><h3>Thresholds</h3>'
        + '<p class="hint" style="margin-bottom:12px">These decide what passes. '
        + 'Everything that passes is notified — there are no extra gates.</p>'
        // Ranges chosen against real data, not intuition: 91% of observed
        // value factors are below 1.0, and a negative discount is a legitimate
        // setting ("accept up to 200 CHF over my estimate").
        + slider('Min value factor', 'min_value_factor', 0, 10, 0.1,
                 v => Number(v) ? Number(v).toFixed(1) + 'x' : 'no minimum', 1.5)
        + slider('Min absolute discount', 'min_profit', -1000, 2000, 10,
                 v => Math.round(v) + ' CHF', 0)
        + slider('Max asking price', 'max_price', 0, 3000, 50,
                 v => Math.round(v) + ' CHF', 1000)
        + slider('Max distance', 'max_distance_km', 0, 300, 5,
                 v => Number(v) ? Math.round(v) + ' km' : 'no limit', 0)
        + '</div>'

        + '<div class="card" style="margin-top:14px"><h3>Term scoring</h3>'
        + '<p class="hint" style="margin-bottom:12px">The sampler that decides which '
        + 'search terms are worth querying. Over-pruning is the expensive mistake and '
        + 'an invisible one: a term that stops being queried can never prove itself '
        + 'again. Blank means the shipped default.</p>'
        + slider('History decay per run', 'term_decay', 0.5, 0.99, 0.01,
                 v => Number(v).toFixed(2), 0.9)
        + slider('Runs before scoring starts', 'term_min_observations', 1, 20, 1,
                 v => Math.round(v) + ' runs', 3)
        + slider('Share reserved for re-testing', 'term_exploration_share', 0, 0.5, 0.01,
                 v => Math.round(v * 100) + '%', 0.1)
        + slider('Stop below expected yield', 'term_tail_min_yield', 0, 1, 0.01,
                 v => Number(v) ? Number(v).toFixed(2) : 'never stop', 0.02)
        + slider('Runs before a term can be dropped', 'term_min_runs_before_trimming',
                 1, 100, 1, v => Math.round(v) + ' runs', 25)
        + '</div>'

        + '<div class="card" style="margin-top:14px"><h3>Marketplaces to scrape</h3>'
        + ['tutti', 'ricardo', 'anibis'].map(m => {
            const on = (huntDraft.platforms || []).includes(m);
            return '<div class="row" style="margin-top:9px">'
                + '<button class="toggle dense' + (on ? ' on' : '') + '" role="switch"'
                + ' aria-checked="' + on + '" aria-label="' + m + '"'
                + ' onclick="toggleHuntMarket(\'' + m + '\', this)"></button>'
                + '<span class="' + (on ? 'm-' + m : 'muted') + '">' + m + '</span></div>';
        }).join('')
        + '</div>';
}

function saveBar() {
    return '<div class="sticky-save">'
        + '<span id="hunt-save-status" class="muted" role="status" aria-live="polite">'
        + 'Changes save as you make them.</span>'
        + '<div class="right">'
        + '<button class="btn danger" onclick="deleteHunt()">Delete hunt</button>'
        + '</div></div>';
}

// ─── Saving ────────────────────────────────────────────────
// There is no Save button. Each control writes its own field, so the hunt on
// screen is the hunt that runs. The scrape reads these values on its next
// cycle, and a form you had to remember to save could send it out with settings
// you thought you had changed.

const huntSaveTimers = {};

// `forHunt` guards a late write finishing after you moved on: reporting "Saved"
// on a hunt whose fields you never touched is worse than saying nothing. A
// failure is still worth showing, since it is the only notice you get.
function huntStatus(text, bad, forHunt) {
    if (forHunt != null && forHunt !== openHuntId && !bad) return;
    const el = document.getElementById('hunt-save-status');
    if (!el) return;
    el.textContent = text;
    el.className = bad ? 'diag bad' : 'muted';
}

// Both the hunt and the value are captured now, not read when the timer fires.
// Reading `huntDraft` late meant that opening another hunt during the debounce
// sent THAT hunt's value to THIS hunt's id -- it renamed one hunt to another's
// name in testing. The timer is keyed by hunt as well as field, so switching
// hunts cannot cancel a write that is still owed to the previous one.
function pushHunt(key, delay) {
    const id = openHuntId;
    const value = huntDraft[key];
    const timer = id + ':' + key;

    clearTimeout(huntSaveTimers[timer]);
    huntSaveTimers[timer] = setTimeout(async () => {
        huntStatus('Saving…', false, id);
        const body = {};
        body[key] = value;
        try {
            const res = await (await fetch(API + '/api/search-items/' + id, {
                method: 'PUT', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            })).json();
            if (res.error) return huntStatus('Failed: ' + res.error, true, id);
            huntStatus('Saved.', false, id);
            // The list and the rail both show the name and the marketplaces.
            if (key === 'name' || key === 'platforms') refreshRail();
        } catch (e) {
            huntStatus('Failed: ' + e.message, true, id);
        }
    }, delay || 0);
}

// The webhook has its own endpoint and is write-only, so it saves when you
// leave the field. A debounced save would store half-typed URLs over a working
// one.
async function huntWebhookCommitted(input) {
    const url = input.value.trim();
    if (!url) return;
    huntStatus('Saving…');
    try {
        const res = await (await fetch(API + '/api/search-items/' + openHuntId + '/webhook', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ webhook_url: url }),
        })).json();
        if (res.error) return huntStatus('Failed: ' + res.error, true);
        huntStatus('Webhook saved.');
        input.value = '';
        input.placeholder = '•••••••• (saved — type to replace)';
    } catch (e) {
        huntStatus('Failed: ' + e.message, true);
    }
}

// Typed-into fields update state without re-rendering; re-rendering would
// destroy the input mid-keystroke and lose the caret. The write is debounced so
// a sentence typed into a textarea is one request, not forty.
function markDirtyField(key, value, type) {
    huntDraft[key] = type === 'number'
        ? (value === '' ? null : Number(value))
        : (value === '' ? null : value);
    pushHunt(key, 600);
}

// Committing a slider changes exactly two things on screen: the readout
// (already updated during the drag) and whether it still reads "inherited".
// Rebuilding the whole screen to achieve that also rebuilt the scroller, so
// every adjustment threw you back to the top of the tab.
function markDirty(key, value, type) {
    huntDraft[key] = type === 'number'
        ? (value === '' ? null : Number(value))
        : (value === '' ? null : value);
    dropInheritedPill(key);
    pushHunt(key);          // the drag already ended, so write at once
}

// A pinned value is no longer inherited. Only ever removes the badge -- the
// way back to inherited is Revert, which re-renders anyway.
function dropInheritedPill(key) {
    const input = document.getElementById('h-' + key);
    const pill = input && input.parentElement.querySelector('.pill');
    if (pill) pill.remove();
}

// The whole visible state of a toggle. Kept in one place so an in-place update
// cannot drift from what the markup renders on a fresh paint.
function setToggle(button, on) {
    if (!button) return;
    button.classList.toggle('on', on);
    button.setAttribute('aria-checked', on);
}

function toggleHuntMarket(m, button) {
    const list = (huntDraft.platforms || []).slice();
    const i = list.indexOf(m);
    if (i >= 0) list.splice(i, 1); else list.push(m);
    huntDraft.platforms = list;

    const on = i < 0;
    setToggle(button, on);
    const label = button && button.nextElementSibling;
    if (label) label.className = on ? 'm-' + m : 'muted';
    pushHunt('platforms');
}

async function deleteHunt() {
    if (!confirm('Delete this hunt? Its listings stay but lose their hunt.')) return;
    await fetch(API + '/api/search-items/' + openHuntId, { method: 'DELETE' });
    await refreshRail();
    renderHuntList();
}

// Goods or home: the two kinds share almost nothing in their settings, so the
// choice is made up front (see homehunt.js).
function newHunt() { newHuntDialog(); }

// ─── Describing a hunt ─────────────────────────────────────
// The server drafts and creates the hunt in the background; this side only
// starts the job and watches it. Closing the tab no longer throws the work
// away, and the hunt turns up whenever you next look.

async function describeHunt() {
    const text = prompt('Describe what you are hunting for');
    if (!text || !text.trim()) return;
    await startDraft(text.trim());
}

async function startDraft(request) {
    let job;
    try {
        job = await (await fetch(API + '/api/search-items/generate', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ prompt: request }),
        })).json();
    } catch (e) {
        return alert('Could not reach the server: ' + e.message);
    }
    if (job.error) return alert(job.error);

    // Rendered before the first poll comes back, so the click has an effect
    // immediately rather than three seconds later.
    draftJobs = draftJobs.concat([job]);
    paintDrafts();
    schedulePoll(2000);
}

function schedulePoll(delay) {
    clearTimeout(draftPollTimer);
    draftPollTimer = setTimeout(pollDraftJobs, delay);
}

function paintDrafts() {
    if (currentScreen === 'hunts' && openHuntId === null) renderHuntList();
    renderRailHunts();
}

async function pollDraftJobs() {
    let jobs;
    try {
        jobs = (await (await fetch(API + '/api/search-items/generate')).json()).jobs || [];
    } catch (e) {
        return schedulePoll(6000);      // server restarting; keep watching
    }

    // A finished draft is a new hunt, so the list has to reload before the
    // placeholder goes away -- otherwise the row disappears a beat before the
    // hunt it became shows up, and the click looks like it did nothing.
    const done = jobs.filter(j => j.status === 'done');
    if (done.length) {
        await Promise.all(done.map(j =>
            fetch(API + '/api/search-items/generate/' + j.id, { method: 'DELETE' })));
        freshHuntIds = done.map(j => j.item_id).filter(id => id != null);
        await refreshRail();
        // The highlight is a pointer, not a state: drop it once it has been
        // seen so the row settles into an ordinary one.
        setTimeout(() => { freshHuntIds = []; paintDrafts(); }, 12000);
    }

    draftJobs = jobs.filter(j => j.status !== 'done');
    paintDrafts();
    if (drafting()) schedulePoll(3000);
}

async function retryDraft(jobId) {
    const job = draftJobs.find(j => j.id === jobId);
    if (!job) return;
    await dismissDraft(jobId);
    await startDraft(job.request);
}

async function dismissDraft(jobId) {
    draftJobs = draftJobs.filter(j => j.id !== jobId);
    paintDrafts();
    await fetch(API + '/api/search-items/generate/' + jobId, { method: 'DELETE' });
}
