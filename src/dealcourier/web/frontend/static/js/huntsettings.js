// A hunt's Settings tab, and creating a hunt.
//
// One generic form from the field lists below. There is no Save button: each
// control writes its own field as it changes (typed ones debounce), so the
// hunt on screen is the hunt that runs. A "c.<name>" key lives inside the
// hunt's place criteria. Which cards show follows from the configuration:
// its generators (places to search, or search terms) and components.

// [key, label, type, options or hint, hint]
const GENERAL = [
    ['name', 'Name', 'text'],
    ['model', 'Model', 'text', 'Blank uses the global evaluation model.'],
    ['vision_model', 'Photo model', 'text', 'Blank uses the global photo model.'],
    ['eval_hint', 'What matters to you', 'textarea', 'Read by the judge for every listing.'],
    ['knowledge_base', 'Valuation notes', 'textarea', 'Read first, every time: models, typical prices, red flags.'],
];
// Price, rooms, area and every other limit are metrics (Metrics card): the
// searches read their bounds from the price, rooms and living_area_m2 ones.
const PLACED = [
    ['c.offer_type', 'Offer', 'choice', { rent: 'Rent', buy: 'Buy' }],
    ['c.categories', 'Kind', 'multi', { apartment: 'Flat', house: 'House', room: 'Room in a shared flat' }],
    ['c.alert_guarantees', 'My alert emails already filter for', 'multi',
     { balcony: 'Balcony', not_ground_floor: 'Not ground floor' }],
];
const ITEMS = [
    ['search_terms_specific_prompt', 'Specific search terms: what to generate', 'textarea'],
    ['search_terms_general_prompt', 'General search terms: what to generate', 'textarea'],
    ['search_terms_specific_count', 'How many specific terms', 'number'],
    ['search_terms_general_count', 'How many general terms', 'number'],
    ['term_decay', 'Term history decay per query', 'number', 'Blank uses the default.'],
    ['term_min_observations', 'Queries before a term is scored', 'number', 'Blank uses the default.'],
];
const METRIC_TYPES = [['number', 'number'], ['bool', 'yes/no'], ['choice', 'choice'], ['text', 'text'],
                      ['score', 'score 0-100']];
const MARKER_SOURCES = [['listing', 'listing data'], ['alert', 'alert email'], ['text', 'AI reads the text'],
                        ['photos', 'AI sees the photos']];

// Yours, not the hunt's: which hunts you follow and whether any device of yours takes alerts.
let huntAlerts = { hunts: [], devices: [] };

async function renderHuntSettings() {
    const [d, n] = await Promise.all([ws.columns.length ? null : api('/hunts/' + ws.id + '/items?limit=1'),
                                      api('/notifications')]);
    if (ws && d && !d.error) Object.assign(ws, { columns: d.columns, display: d.display });
    if (!n.error) huntAlerts = n;
    if (ws && ws.tab === 'settings') paintSettings();
}

function paintSettings() {
    const body = document.getElementById('ws-body');
    if (!body) return;
    const old = body.querySelector('.page'), top = old ? old.scrollTop : 0;
    const h = ws.hunt, placed = (h.generators || []).includes('areas');
    body.innerHTML = '<div class="page settings-col">'
        + '<div class="card"><div class="row">' + switchHtml(h.enabled, 'Enabled', 'setFlag(&quot;enabled&quot;, this)')
        + '<span>Searching and judging</span></div>' + alertRow()
        + '<div class="fields">' + GENERAL.map(field).join('') + '</div></div>'
        + (placed ? '<div class="card"><h3>What</h3><div class="fields">' + PLACED.map(field).join('') + '</div></div>'
                  : '<div class="card"><h3>How to search</h3><div class="fields">'
                    + ITEMS.map(field).join('') + '</div></div>')
        + (h.property_criteria ? placesCard(placed) : '')
        + metricsCard() + displayCard() + sourcesCard()
        + '<div class="sticky-save"><span id="hs-status" class="muted" role="status" aria-live="polite">'
        + 'Changes save as you make them.</span><button class="btn danger right" onclick="deleteHunt()">'
        + 'Delete hunt</button></div></div>';
    body.querySelector('.page').scrollTop = top;
    if (h.property_criteria) buildEditorMap(h.property_criteria, () => pushHunt('property_criteria'));
}

// Off until you turn it on: every hunt alerting everyone who can see it
// would make a shared hunt everybody's noise.
function alertRow() {
    const on = huntAlerts.hunts.includes(ws.id), n = huntAlerts.devices.length;
    return '<div class="row">' + switchHtml(on, 'Alert me', 'toggleHuntAlert(this)') + '<div><span>Alert me</span>'
        + '<div class="hint">' + (!n ? 'No device of yours takes alerts yet: <a href="#/settings">turn them on</a> first.'
            : 'Its passes are pushed to your ' + (n > 1 ? n + ' devices' : 'device') + ', from when you turn this on.')
        + '</div></div></div>';
}

async function toggleHuntAlert(button) {
    const id = ws.id, on = setToggle(button, !huntAlerts.hunts.includes(id));
    huntStatus('Saving…', false, id);
    const res = await api('/notifications/hunts/' + id, 'PUT', { on });
    if (res.error) {
        setToggle(button, !on);
        return huntStatus('Failed: ' + res.error, true, id);
    }
    huntAlerts.hunts = on ? huntAlerts.hunts.concat([id]) : huntAlerts.hunts.filter(h => h !== id);
    huntStatus(on ? 'You get this hunt\'s alerts.' : 'No more alerts from this hunt.', false, id);
}

function value(key) {
    return key.startsWith('c.') ? (ws.hunt.property_criteria || {})[key.slice(2)] : ws.hunt[key];
}

function field([key, label, type, extra, hint]) {
    if (typeof extra === 'string') [hint, extra] = [extra, null];
    const v = value(key), id = 'hs-' + key.replace('.', '-'), k = esc(JSON.stringify(key));
    const help = hint ? '<div class="hint">' + esc(hint) + '</div>' : '';
    const labelled = '<label for="' + id + '">' + esc(label) + '</label>';
    if (type === 'bool') {
        return '<div class="field row">' + switchHtml(v, label, 'setFlag(' + k + ', this)')
            + '<div>' + esc(label) + help + '</div></div>';
    }
    if (type === 'choice' || type === 'multi') {
        return '<div class="field wide"><label>' + esc(label) + '</label>' + chips(Object.entries(extra),
            [].concat(v ?? []), 'setChoice.bind(null, ' + k + ', ' + (type === 'multi') + ')') + help + '</div>';
    }
    if (type === 'textarea') {
        return '<div class="field wide">' + labelled + '<textarea id="' + id + '" oninput="setField(' + k
            + ', this.value)">' + esc(v || '') + '</textarea>' + help + '</div>';
    }
    return '<div class="field">' + labelled + '<input id="' + id + '" type="' + (type === 'number' ? 'number" step="any' : 'text')
        + '" value="' + esc(v ?? '') + '" oninput="setField(' + k + ', this.value, ' + (type === 'number') + ')">'
        + help + '</div>';
}

function put(key, v, delay) {
    if (key.startsWith('c.')) {
        ws.hunt.property_criteria[key.slice(2)] = v;
        pushHunt('property_criteria', delay);
    } else {
        ws.hunt[key] = v;
        pushHunt(key, delay);
    }
}

// Typed into: no repaint, which would lose the caret.
function setField(key, raw, numeric) { put(key, raw === '' ? null : numeric ? Number(raw) : raw, 600); }
function setFlag(key, button) { put(key, setToggle(button, !value(key)), 0); }

function setChoice(key, multi, v) {
    let next = v;
    if (multi) {
        next = [].concat(value(key) || []);
        toggleIn(next, v);
        if (key === 'c.categories' && !next.length) return;   // an empty list would search nothing
    } else if (value(key) === v && key === 'c.min_oev_class') {
        next = null;
    }
    put(key, next, 0);
    paintSettings();
}

function huntStatus(text, bad, forHunt) {
    // A late save for a hunt you moved away from says nothing unless it failed.
    if (forHunt !== (ws && ws.id) && !bad) return;
    const el = document.getElementById('hs-status');
    if (!el) return;
    el.textContent = text;
    el.className = bad ? 'diag bad' : 'muted';
}

// The hunt and the value are captured now, not when the timer fires: reading
// them late once sent one hunt's name to another hunt opened meanwhile.
function pushHunt(key, delay, given) {
    const id = ws.id, sent = given !== undefined ? given : ws.hunt[key];
    later('hunt:' + id + ':' + key, delay || 0, async () => {
        huntStatus('Saving…', false, id);
        const res = await api('/search-items/' + id, 'PUT', { [key]: sent });
        if (res.error) return huntStatus('Failed: ' + res.error, true, id);
        huntStatus('Saved.', false, id);
        const i = itemsCache.findIndex(x => x.id === id);
        if (i >= 0) itemsCache[i] = res;
        // Only what the server derives; the rest of ws.hunt is what is being typed.
        if (ws && ws.id === id) Object.assign(ws.hunt, { weights: res.weights, threshold: res.threshold });
        if (key === 'name' || key === 'enabled') {
            await refreshHunts();
            renderRail();
        }
    });
}

function replaceHunt(res) {
    const i = itemsCache.findIndex(x => x.id === res.id);
    if (i >= 0) itemsCache[i] = res;
    if (ws && ws.id === res.id) ws.hunt = res;
}

async function deleteHunt() {
    if (!confirm('Delete this hunt? Its own table, judgements and notes go; the shared listings stay.')) return;
    await api('/search-items/' + ws.id, 'DELETE');
    await refreshHunts();
    location.hash = '#/';
}

// ─── Where: areas and places ───────────────────────────────

function placesCard(areas) {
    const c = ws.hunt.property_criteria;
    const input = (list, i, key, v, extra) => '<input ' + (extra || 'type="text"') + ' value="' + esc(v ?? '') + '"'
        + ' oninput="editPlace(\'' + list + '\', ' + i + ', \'' + key + '\', this.value)">';
    const remove = (list, i) => '<button class="btn sm danger" onclick="removePlace(\'' + list + '\', ' + i + ')">Remove</button>';
    return '<div class="card"><h3>Where</h3>' + (areas ? '<div class="eyebrow">Search areas</div>'
        + ((c.areas || []).map((a, i) => '<div class="place-row">' + input('areas', i, 'label', a.label)
            + '<span class="muted">radius</span>' + input('areas', i, 'radius_km', a.radius_km,
                'type="number" step="0.5" min="0.5" max="60" aria-label="Radius in km"') + '<span class="muted">km</span>'
            + input('areas', i, 'realadvisor_slug', a.realadvisor_slug, 'type="text" placeholder="RealAdvisor slug (auto)"')
            + remove('areas', i) + '</div>').join('') || '<p class="muted">No search area yet: nothing will be searched.</p>')
        + placeSearch('area', 'Add an area: a town, a district, an address…') : '')
        + '<div class="eyebrow gap">Places that matter</div>'
        + ((c.anchors || []).map((a, i) => '<div class="place-row"><span class="anchor-star">★</span>'
            + input('anchors', i, 'label', a.label) + '<span class="muted">at most</span>'
            + input('anchors', i, 'max_minutes', a.max_minutes, 'type="number" step="1" min="1" placeholder="any"')
            + '<span class="muted">min</span>' + remove('anchors', i) + '</div>').join('')
           || '<p class="muted">Add work, a university or anyone you visit often to get travel times.</p>')
        + placeSearch('anchor', 'Add a place: your office, a station…')
        + '<div id="editor-map" class="editor-map"></div><p class="hint">Drag a pin to move an area or a place.</p></div>';
}

function editPlace(list, i, key, raw) {
    const c = ws.hunt.property_criteria, p = c[list][i];
    p[key] = key === 'radius_km' ? Math.max(0.5, Number(raw) || 0.5)
        : key === 'max_minutes' ? (raw === '' ? null : Number(raw)) : raw || (key === 'label' ? '' : null);
    if (key === 'radius_km') drawEditor(c, () => pushHunt('property_criteria'), false);
    pushHunt('property_criteria', 600);
}

function removePlace(list, i) {
    ws.hunt.property_criteria[list].splice(i, 1);
    pushHunt('property_criteria');
    paintSettings();
}

function placeSearch(kind, placeholder) {
    return '<div class="place-search"><input type="text" class="round" placeholder="' + esc(placeholder) + '"'
        + ' autocomplete="off" oninput="searchPlaces(\'' + kind + '\', this.value)">'
        + '<div class="place-results" id="results-' + kind + '" hidden></div></div>';
}

let placeResults = [];

function searchPlaces(kind, text) {
    const box = document.getElementById('results-' + kind);
    if (text.trim().length < 2) { box.hidden = true; return; }
    later('places', 250, async () => {
        placeResults = (await api('/geo/search?q=' + encodeURIComponent(text))).results || [];
        box.innerHTML = placeResults.length ? placeResults.map((r, i) => '<button onclick="pickPlace(\'' + kind + '\', '
            + i + ')">' + esc(r.label) + '</button>').join('') : '<div class="muted">No match.</div>';
        box.hidden = false;
    });
}

function pickPlace(kind, i) {
    const r = placeResults[i], c = ws.hunt.property_criteria;
    // "Zürich (ZH)" reads better in a list as "Zürich".
    const label = r.label.replace(/\s*\(.*\)\s*$/, '').trim();
    if (kind === 'area') c.areas = (c.areas || []).concat([{ label, lat: r.lat, lon: r.lon, radius_km: 3 }]);
    else c.anchors = (c.anchors || []).concat([{ label, lat: r.lat, lon: r.lon, country: r.country, max_minutes: 30 }]);
    pushHunt('property_criteria');
    paintSettings();
}

// ─── Metrics, row columns, sources ─────────────────────────

let metricNames = null;   // what formulas can read, from the preview endpoint
let openMetric = null;    // the metric whose editor stays open across repaints

function metricsCard() {
    const list = ws.hunt.metrics || [];
    return '<div class="card"><h3>Metrics</h3><p class="hint">Everything worked out or asked about each '
        + 'listing. A formula is computed from what the listing says (<code>price / living_area_m2</code>); '
        + 'a question is answered by the AI; a score is rated 0-100 by the judge and weighted into the rank. '
        + 'A listing missing an input shows —. Give a metric a pass rule and it gates: listings that miss '
        + 'it stop there. Pinned metrics show under the price on each listing.</p>'
        + '<details class="mnames" ontoggle="if (this.open) loadMetricNames()"><summary>What formulas can read'
        + '</summary><div id="mnames" class="hint">Loading…</div></details>'
        + list.map(metricRow).join('')
        + '<button class="btn sm" onclick="addMetric()">Add metric</button></div>';
}

function source(m) { return m.type === 'score' ? 'score' : m.ask != null ? 'ask' : 'formula'; }

function metricRow(m, i) {
    const src = source(m), on = (k, v) => 'editMetric(' + i + ', \'' + k + '\', ' + v + ')';
    const summary = '<summary><span class="mlabel">' + esc(m.label || m.name) + '</span>'
        + '<span class="muted">' + esc(src === 'formula' ? m.formula || '' : src === 'score' ? 'score ×' + num(m.weight, 2)
            : 'AI: ' + (m.ask || '')) + '</span>'
        + (m.pass ? '<span class="pill">' + esc(passText(m)) + '</span>' : '')
        + (m.pin ? '<span class="pill good">pinned</span>' : '') + '</summary>';
    const kind = src === 'score' ? '' : chips([['formula', 'Formula'], ['ask', 'AI answers']], [src],
        'metricSource.bind(null, ' + i + ')');
    const body = src === 'formula'
        ? '<input type="text" class="mono" placeholder="price / living_area_m2" value="' + esc(m.formula || '') + '"'
          + ' aria-label="Formula" oninput="' + metricEdit(i, 'formula', 'this.value') + '; previewMetric(' + i + ')">'
          + '<div class="hint" id="mprev-' + i + '"></div>'
        : '<textarea rows="2" aria-label="' + (src === 'score' ? 'What it rates' : 'Question') + '" placeholder="'
          + (src === 'score' ? 'What the judge rates, 0 to 100' : 'Phrase yes/no questions so yes means keep it')
          + '" oninput="' + metricEdit(i, 'ask', 'this.value') + '">' + esc(m.ask || '') + '</textarea>'
          + (src === 'ask' ? chips(MARKER_SOURCES, m.sources || [], 'metricSourceOf.bind(null, ' + i + ')') : '')
          + (m.type === 'choice' && src === 'ask' ? '<input type="text" placeholder="Choices, comma-separated" value="'
             + esc((m.choices || []).join(', ')) + '" oninput="' + metricEdit(i, 'choices', 'splitList(this.value)') + '">' : '');
    return '<details class="marker metric"' + (openMetric === i ? ' open' : '') + ' ontoggle="if (this.open) openMetric = '
        + i + '">' + summary
        + '<div class="row"><input type="text" value="' + esc(m.name) + '" aria-label="Column name" title="Column name"'
        + ' oninput="' + metricEdit(i, 'name', 'this.value') + '"><input type="text" class="grow" value="' + esc(m.label || '')
        + '" placeholder="Label" aria-label="Label" oninput="' + metricEdit(i, 'label', 'this.value') + '">'
        + '<select aria-label="Type" onchange="metricType(' + i + ', this.value)">' + METRIC_TYPES.map(([v, l]) =>
            '<option value="' + v + '"' + (v === m.type ? ' selected' : '') + '>' + l + '</option>').join('') + '</select>'
        + '</div>' + kind + body + gateRow(m, i) + looksRow(m, i)
        + '<div class="row">' + (i ? '<button class="btn sm" onclick="moveMetric(' + i + ')">Move up</button>' : '')
        + '<button class="btn sm danger right" onclick="removeMetric(' + i + ')">Remove</button></div></details>';
}

function numberIn(i, key, v, label, extra) {
    return '<input type="number" step="any" value="' + esc(v ?? '') + '" placeholder="' + label + '" aria-label="'
        + label + '" ' + (extra || '') + ' oninput="editMetric(' + i + ', \'' + key + '\', numOrNull(this.value))">';
}

function gateRow(m, i) {
    const p = m.pass || {};
    let rule;
    if (m.type === 'number' || m.type === 'score') {
        rule = numberIn(i, 'pass.min', p.min, 'min') + numberIn(i, 'pass.max', p.max, 'max');
    } else if (m.type === 'bool') {
        rule = chips([['', 'no gate'], [true, 'must be yes'], [false, 'must be no']], [p.is ?? ''],
                     'metricIs.bind(null, ' + i + ')');
    } else {
        rule = '<input type="text" placeholder="Allowed values, comma-separated (blank: no gate)" value="'
            + esc((p.in || []).join(', ')) + '" oninput="editMetric(' + i + ', \'pass.in\', splitList(this.value))">';
    }
    return '<div class="row wrap"><span class="eyebrow">Pass</span>' + rule
        + (m.pass ? switchHtml(m.if_unknown === 'fail', 'Unknown fails', 'editMetric(' + i + ', \'if_unknown\', \''
            + (m.if_unknown === 'fail' ? 'pass' : 'fail') + '\', true)') + '<span class="muted">unknown fails</span>' : '')
        + (m.type === 'score' ? '<span class="muted">weight</span>' + numberIn(i, 'weight', m.weight, 'weight', 'min="0"') : '')
        + '</div>';
}

function looksRow(m, i) {
    const text = (key, v, label) => '<input type="text" value="' + esc(v ?? '') + '" placeholder="' + label + '"'
        + ' aria-label="' + label + '" oninput="editMetric(' + i + ', \'' + key + '\', this.value || null)">';
    return '<div class="row wrap">' + switchHtml(m.pin, 'Pinned', 'editMetric(' + i + ', \'pin\', ' + !m.pin + ', true)')
        + '<span class="muted">pin to the top</span>'
        + (m.type === 'number' || m.type === 'score' ? text('unit', m.unit, 'unit, or money')
            + numberIn(i, 'decimals', m.decimals, 'decimals', 'min="0" max="6" step="1"')
            + '<select aria-label="Better" onchange="editMetric(' + i + ', \'better\', this.value || null, true)">'
            + [['', 'no colour'], ['lower', 'lower is better'], ['higher', 'higher is better']].map(([v, l]) =>
                '<option value="' + v + '"' + ((m.better || '') === v ? ' selected' : '') + '>' + l + '</option>').join('')
            + '</select>' + (m.better ? numberIn(i, 'good', m.good, 'good at') + numberIn(i, 'bad', m.bad, 'bad at') : '')
            : '') + '</div>';
}

// The handler that writes one key of metric i, as markup.
function metricEdit(i, key, v) { return 'editMetric(' + i + ', \'' + key + '\', ' + v + ')'; }

function numOrNull(raw) { return raw === '' ? null : Number(raw); }
function splitList(raw) { return raw.split(',').map(s => s.trim()).filter(Boolean); }

function pushMetrics(repaint) {
    pushHunt('metrics', repaint ? 0 : 700, structuredClone(ws.hunt.metrics));
    if (repaint) paintSettings();
}

function editMetric(i, key, v, repaint) {
    const m = ws.hunt.metrics[i];
    if (key.startsWith('pass.')) {
        const p = { ...(m.pass || {}) }, k = key.slice(5);
        if (v == null || (Array.isArray(v) && !v.length)) delete p[k]; else p[k] = v;
        m.pass = Object.keys(p).length ? p : null;
        if (!m.pass) m.if_unknown = 'pass';
    } else {
        m[key] = v;
    }
    openMetric = i;
    pushMetrics(repaint);
}

function metricIs(i, v) { editMetric(i, 'pass.is', v === '' ? null : v, true); }

function metricType(i, type) {
    const m = ws.hunt.metrics[i];
    m.type = type;
    m.pass = null;
    m.if_unknown = 'pass';
    if (type === 'score') Object.assign(m, { formula: null, ask: m.ask || m.label || m.name, weight: m.weight ?? 1 });
    else if (m.formula == null && m.ask == null) m.formula = '';
    openMetric = i;
    pushMetrics(true);
}

function metricSource(i, src) {
    const m = ws.hunt.metrics[i];
    if (src === 'formula') Object.assign(m, { formula: m.formula || '', ask: null });
    else Object.assign(m, { ask: m.ask || '', formula: null, sources: m.sources && m.sources.length ? m.sources : ['text'] });
    openMetric = i;
    pushMetrics(true);
}

function metricSourceOf(i, s) {
    const list = ws.hunt.metrics[i].sources;
    toggleIn(list, s);
    if (!list.length) list.push('text');
    openMetric = i;
    pushMetrics(true);
}

function addMetric() {
    const n = (ws.hunt.metrics || []).length + 1;
    ws.hunt.metrics = (ws.hunt.metrics || []).concat([{ name: 'metric_' + n, label: '', type: 'number', formula: '',
        ask: null, sources: [], choices: [], pass: null, if_unknown: 'pass', weight: null, pin: false, unit: null,
        decimals: null, better: null, good: null, bad: null }]);
    openMetric = n - 1;
    paintSettings();   // saved once it has a formula: an empty one is refused
}

function removeMetric(i) {
    if (!confirm('Remove the metric "' + (ws.hunt.metrics[i].label || ws.hunt.metrics[i].name) + '"? Its column is '
                 + 'hidden, not deleted.')) return;
    ws.hunt.metrics.splice(i, 1);
    openMetric = null;
    pushMetrics(true);
}

function moveMetric(i) {
    const list = ws.hunt.metrics;
    [list[i - 1], list[i]] = [list[i], list[i - 1]];
    openMetric = i - 1;
    pushMetrics(true);
}

// The formula on the latest listings, as it is typed.
function previewMetric(i) {
    const m = ws.hunt.metrics[i], id = ws.id;
    later('mprev', 400, async () => {
        const el = document.getElementById('mprev-' + i);
        if (!el || !m.formula) return;
        const res = await api('/hunts/' + id + '/metrics/preview', 'POST', { formula: m.formula, type: m.type });
        if (res.error) { el.textContent = res.error; el.className = 'hint bad'; return; }
        el.className = 'hint';
        el.textContent = (res.rows || []).length ? 'On the latest listings: ' + res.rows.map(r =>
            metricText({ ...m, value: r.value }, {})).join(' · ') : 'No listings yet to try it on.';
    });
}

async function loadMetricNames() {
    const el = document.getElementById('mnames');
    if (!metricNames) {
        const res = await api('/hunts/' + ws.id + '/metrics/preview', 'POST', { formula: '0' });
        metricNames = res.error ? null : res;
    }
    if (el) el.innerHTML = metricNames ? '<b>Fields</b> ' + metricNames.names.map(n => '<code>' + esc(n) + '</code>').join(' ')
        + '<br><b>Functions</b> ' + metricNames.functions.map(n => '<code>' + esc(n) + '()</code>').join(' ')
        + '<br>Arithmetic, comparisons, <code>and</code> / <code>or</code> / <code>not</code>, '
        + '<code>x if cond else y</code>, <code>in ["a", "b"]</code>.' : 'Could not load the fields.';
}

function displayCard() {
    if (!ws.columns.length) return '';
    return '<div class="card"><h3>On each row</h3><p class="hint">The columns a list row shows.</p>'
        + chips(ws.columns.map(c => [c.name, c.label]), ws.display, 'toggleDisplay') + '</div>';
}

function toggleDisplay(name) {
    const list = ws.display.slice();
    toggleIn(list, name);
    ws.display = list;
    pushHunt('display', 0, list);
    paintSettings();
}

function sourcesCard() {
    const on = ws.hunt.platforms || [];
    return '<div class="card"><h3>Sources</h3>' + (ws.hunt.sources_allowed || []).map(s => '<div class="row">'
        + switchHtml(on.includes(s), s, 'toggleSource(\'' + s + '\', this)') + '<span class="m-' + s + '">' + s
        + '</span></div>').join('') + '<p class="hint">Sources that block automated access are never scraped; '
        + 'alert-email sources arrive through the mailbox in Settings.</p></div>';
}

function toggleSource(source, button) {
    const list = (ws.hunt.platforms || []).slice();
    toggleIn(list, source);
    setToggle(button, list.includes(source));
    ws.hunt.platforms = list;
    pushHunt('platforms');
}

// ─── Creating a hunt ───────────────────────────────────────

// A preset only pre-fills the hunt; everything stays editable in Settings.
async function newHuntDialog() {
    const presets = await api('/search-items/presets');
    if (presets.error) return alert(presets.error);
    openModal('<h3>New hunt</h3><div class="field"><label for="new-name">Name</label>'
        + '<input type="text" id="new-name" placeholder="e.g. 3.5 rooms near work"></div><div class="kind-pick">'
        + presets.map(p => '<button class="kind-option" onclick="createHunt(\'' + p.name + '\')"><b>'
            + esc(p.label) + '</b><span>' + esc(p.about) + '</span></button>').join('')
        + '</div><div class="row"><button class="btn tertiary right" onclick="closeModal()">Cancel</button></div>');
}

async function createHunt(preset) {
    const name = document.getElementById('new-name').value.trim() || 'New hunt';
    const created = await api('/search-items', 'POST', { name, preset });
    closeModal();
    if (created.error) return alert(created.error);
    await refreshHunts();
    // Straight into Settings: a hunt is useless until it says what it wants.
    location.hash = '#/hunt/' + created.id + '/settings';
}
