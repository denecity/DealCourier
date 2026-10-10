// The home-hunt editor, and the "goods or home?" choice when creating a hunt.
//
// A home hunt has no search terms. It is a place (one or more areas), a few
// hard bounds, the places that matter to you (anchors, for commute times) and
// how strict the judgement is. Everything lives in one JSON object on the hunt,
// `property_criteria`, and every control writes the whole object back -- same
// save-as-you-go model as the goods editor, through the same pushHunt().

const FEATURE_LABELS = {
    balcony: 'Balcony / terrace', lift: 'Lift', parking: 'Parking',
    dishwasher: 'Dishwasher', washing_machine: 'Own washing machine',
    pets_allowed: 'Pets allowed', garden: 'Garden', view: 'View',
    wheelchair: 'Wheelchair access', minergie: 'Minergie',
};
const CATEGORY_LABELS = { apartment: 'Flat', house: 'House', room: 'WG room' };

function crit() {
    if (!huntDraft.property_criteria) huntDraft.property_criteria = {};
    return huntDraft.property_criteria;
}

function pushCriteria(delay) {
    pushHunt('property_criteria', delay);
}

function critChips(key, options, multi) {
    const c = crit();
    return '<div class="fchips">' + Object.entries(options).map(([value, label]) => {
        const on = multi ? (c[key] || []).includes(value) : c[key] === value;
        return '<button class="chip' + (on ? ' on' : '') + '" onclick="setCritChoice(\'' + key
            + '\', \'' + value + '\', ' + !!multi + ')">' + esc(label) + '</button>';
    }).join('') + '</div>';
}

function setCritChoice(key, value, multi) {
    const c = crit();
    if (multi) {
        const list = (c[key] || []).slice();
        toggleIn(list, value);
        // At least one category: an empty list would silently search nothing.
        if (key === 'categories' && !list.length) return;
        c[key] = list;
    } else {
        c[key] = c[key] === value && key === 'min_oev_class' ? null : value;
    }
    renderHuntSettings();
    pushCriteria();
}

function critNumber(label, key, unit, hint) {
    const value = crit()[key];
    return '<div class="field"><label for="c-' + key + '">' + esc(label) + '</label>'
        + '<div class="fnum-in"><input id="c-' + key + '" type="number" step="any" placeholder="any"'
        + ' value="' + (value == null ? '' : esc(String(value))) + '"'
        + ' oninput="setCritNumber(\'' + key + '\', this.value)">'
        + (unit ? '<small>' + esc(unit) + '</small>' : '') + '</div>'
        + (hint ? '<div class="hint">' + esc(hint) + '</div>' : '') + '</div>';
}

function setCritNumber(key, value) {
    crit()[key] = value === '' ? null : Number(value);
    pushCriteria(600);
}

function critToggle(label, key, hint, fallback) {
    const c = crit();
    const on = c[key] == null ? fallback : !!c[key];
    return '<div class="row" style="margin-top:10px;align-items:flex-start">'
        + '<button class="toggle dense' + (on ? ' on' : '') + '" role="switch" aria-checked="' + on + '"'
        + ' aria-label="' + esc(label) + '" onclick="toggleCrit(\'' + key + '\', ' + fallback + ', this)"></button>'
        + '<div><div>' + esc(label) + '</div>' + (hint ? '<div class="hint">' + esc(hint) + '</div>' : '')
        + '</div></div>';
}

function toggleCrit(key, fallback, button) {
    const c = crit();
    c[key] = !(c[key] == null ? fallback : c[key]);
    setToggle(button, c[key]);
    pushCriteria();
}

// ─── Places: areas and anchors ─────────────────────────────

let placeTimer = null;

function placeSearch(kind, placeholder) {
    return '<div class="place-search">'
        + '<input class="round" id="place-' + kind + '" placeholder="' + esc(placeholder) + '"'
        + ' autocomplete="off" oninput="searchPlaces(\'' + kind + '\', this.value)">'
        + '<div class="place-results" id="place-results-' + kind + '" hidden></div></div>';
}

function searchPlaces(kind, text) {
    clearTimeout(placeTimer);
    const box = document.getElementById('place-results-' + kind);
    if (text.trim().length < 2) { box.hidden = true; return; }
    placeTimer = setTimeout(async () => {
        let results = [];
        try {
            results = (await (await fetch(API + '/api/geo/search?q=' + encodeURIComponent(text))).json()).results || [];
        } catch (e) { /* leave the box empty */ }
        window._placeResults = results;
        box.innerHTML = results.length ? results.map((r, i) =>
            '<button onclick="pickPlace(\'' + kind + '\', ' + i + ')">' + esc(r.label) + '</button>').join('')
            : '<div class="muted" style="padding:8px 10px">No match.</div>';
        box.hidden = false;
    }, 250);
}

function pickPlace(kind, index) {
    const r = (window._placeResults || [])[index];
    if (!r) return;
    const c = crit();
    // Labels arrive as "Zürich (ZH)" or "Binzmühlestrasse 191 8050 Zürich"; the
    // first part is what reads well in a list and in a search query.
    const label = r.label.replace(/\s*\(.*\)\s*$/, '').trim();
    if (kind === 'area') {
        c.areas = (c.areas || []).concat([{ label, lat: r.lat, lon: r.lon, radius_km: 3 }]);
    } else {
        c.anchors = (c.anchors || []).concat([{ label, lat: r.lat, lon: r.lon, max_minutes: 30 }]);
    }
    renderHuntSettings();
    pushCriteria();
}

function areaRows() {
    const areas = crit().areas || [];
    if (!areas.length) return '<p class="muted" style="margin:8px 0">No search area yet — nothing will be searched.</p>';
    return areas.map((a, i) =>
        '<div class="place-row">'
        + '<input value="' + esc(a.label) + '" aria-label="Area name" oninput="editArea(' + i + ', \'label\', this.value)">'
        + '<span class="muted">radius</span>'
        + '<input type="number" step="0.5" min="0.5" max="60" value="' + a.radius_km + '" aria-label="Radius in km"'
        + ' oninput="editArea(' + i + ', \'radius_km\', this.value)" style="width:70px"><span class="muted">km</span>'
        + '<input value="' + esc(a.realadvisor_slug || '') + '" placeholder="RealAdvisor slug (auto)"'
        + ' title="e.g. stadt-winterthur or 8304-wallisellen. Leave empty to derive it."'
        + ' oninput="editArea(' + i + ', \'realadvisor_slug\', this.value)" style="width:170px">'
        + '<button class="btn sm danger" onclick="removePlace(\'areas\', ' + i + ')">Remove</button>'
        + '</div>').join('');
}

function anchorRows() {
    const anchors = crit().anchors || [];
    if (!anchors.length) return '<p class="muted" style="margin:8px 0">No places yet. Add work, university or anyone you visit often to get commute times.</p>';
    return anchors.map((a, i) =>
        '<div class="place-row">'
        + '<span class="anchor-star">★</span>'
        + '<input value="' + esc(a.label) + '" aria-label="Place name" oninput="editAnchor(' + i + ', \'label\', this.value)">'
        + '<span class="muted">at most</span>'
        + '<input type="number" step="1" min="1" value="' + (a.max_minutes == null ? '' : a.max_minutes) + '"'
        + ' placeholder="any" aria-label="Maximum minutes" oninput="editAnchor(' + i + ', \'max_minutes\', this.value)" style="width:70px">'
        + '<span class="muted">min by public transport</span>'
        + '<button class="btn sm danger" onclick="removePlace(\'anchors\', ' + i + ')">Remove</button>'
        + '</div>').join('');
}

function editArea(i, key, value) {
    const area = crit().areas[i];
    if (key === 'radius_km') area.radius_km = Math.max(0.5, Number(value) || 0.5);
    else area[key] = value || (key === 'realadvisor_slug' ? null : '');
    if (key === 'radius_km' && editorMap) drawEditorGeometry(crit(), () => pushCriteria(), false);
    pushCriteria(600);
}

function editAnchor(i, key, value) {
    const anchor = crit().anchors[i];
    anchor[key] = key === 'max_minutes' ? (value === '' ? null : Number(value)) : value;
    pushCriteria(600);
}

function removePlace(list, i) {
    crit()[list].splice(i, 1);
    renderHuntSettings();
    pushCriteria();
}

function homeSources() {
    return ['flatfox', 'realadvisor', 'tutti', 'comparis', 'homegate', 'immoscout24'].map(m => {
        const on = (huntDraft.platforms || []).includes(m);
        const blurb = {
            flatfox: 'Public API, exact locations, full galleries. Carries much Homegate/ImmoScout24 stock.',
            realadvisor: 'Aggregator incl. Homegate/ImmoScout24. Newest 24 per area each run.',
            tutti: 'Private sublets and WG rooms. Text only; rooms and location are extracted.',
            comparis: 'From your Comparis alert emails (Settings → Listing alert emails). Address, rent, '
                + 'rooms and m², sometimes one photo; no ad text.',
            homegate: 'From your Homegate alert emails. Address, rent, rooms, m² and one photo; linked to '
                + 'the full Flatfox copy when there is one.',
            immoscout24: 'From your ImmoScout24 alert emails. Same as Homegate, which shares its listings: '
                + 'a flat from both is judged once, whichever email came first.',
        }[m];
        return '<div class="row" style="margin-top:9px;align-items:flex-start">'
            + '<button class="toggle dense' + (on ? ' on' : '') + '" role="switch" aria-checked="' + on + '"'
            + ' aria-label="' + m + '" onclick="toggleHuntMarket(\'' + m + '\', this)"></button>'
            + '<div><span class="' + (on ? 'm-' + m : 'muted') + '">' + m + '</span>'
            + '<div class="hint">' + esc(blurb) + '</div></div></div>';
    }).join('')
        + '<p class="hint" style="margin-top:12px">Homegate, ImmoScout24, Comparis and Newhome block '
        + 'automated access and are not scraped. Their listings arrive through Flatfox and RealAdvisor, '
        + 'and through the alert emails above.</p>'
        + '<div class="fgroup" style="margin-top:14px"><div class="eyebrow">My alert emails already filter for</div>'
        + critChips('alert_guarantees', { balcony: 'Balcony', not_ground_floor: 'Not ground floor' }, true)
        + '<div class="hint" style="margin-top:6px">Tick what you set in the Homegate/ImmoScout24/Comparis alerts themselves. '
        + 'Alert emails carry no features or floor, so listings from them are otherwise judged as '
        + '"balcony unknown".</div></div>';
}

function renderPropertySettings() {
    const body = document.getElementById('hunt-tab-body');
    const c = crit();
    body.innerHTML =
        '<div class="card"><h3>Definition</h3><div class="fields">'
        + field('Name', 'name', 'text')
        + field('Notify channel', 'discord_webhook_url_display', 'password', 'Leave blank to use the global webhook.')
        + '</div>'
        + textarea('What matters to you', 'eval_hint',
                   'Read by the evaluator for every listing. "Quiet bedroom side, lots of light, '
                   + 'near the lake, I cycle everywhere, ground floor is a no."')
        + '</div>'

        + '<div class="card" style="margin-top:14px"><h3>What</h3>'
        + '<div class="fgroup"><div class="eyebrow">Offer</div>' + critChips('offer_type', { rent: 'Rent', buy: 'Buy' }) + '</div>'
        + '<div class="fgroup"><div class="eyebrow">Kind</div>' + critChips('categories', CATEGORY_LABELS, true) + '</div>'
        + '<div class="fields">'
        + critNumber('Min rooms', 'rooms_min', 'rooms')
        + critNumber('Max rooms', 'rooms_max', 'rooms')
        + critNumber('Min price', 'price_min', 'CHF', c.offer_type === 'buy' ? 'Purchase price.' : 'Monthly, gross.')
        + critNumber('Max price', 'price_max', 'CHF', c.offer_type === 'buy' ? 'Purchase price.' : 'Monthly, including charges.')
        + critNumber('Min living area', 'area_min', 'm²')
        + critNumber('Max living area', 'area_max', 'm²')
        + '</div>'
        + critToggle('Skip temporary lets and sublets', 'exclude_temporary', 'Untermiete, befristet, short stays.', true)
        + critToggle('Skip furnished', 'exclude_furnished', '', false)
        + '<div class="fgroup" style="margin-top:14px"><div class="eyebrow">Must have</div>'
        + critChips('features', FEATURE_LABELS, true)
        + '<div class="hint" style="margin-top:6px">Checked by the evaluator from the listing\'s features, text '
        + 'and photos — advertisers tick attribute boxes unreliably.</div></div>'
        + '</div>'

        + '<div class="card" style="margin-top:14px"><h3>Where</h3>'
        + '<div class="eyebrow" style="margin-bottom:6px">Search areas</div>'
        + areaRows()
        + placeSearch('area', 'Add an area — town, Kreis, address…')
        + '<div class="eyebrow" style="margin:16px 0 6px">Places that matter</div>'
        + anchorRows()
        + placeSearch('anchor', 'Add a place — ETH Zentrum, your office…')
        + '<div id="hunt-editor-map" class="editor-map"></div>'
        + '<p class="hint">Drag a pin to move an area or a place. Dashed rings on the Homes map show the same areas.</p>'
        + '</div>'

        + '<div class="card" style="margin-top:14px"><h3>Location limits</h3>'
        + '<p class="hint" style="margin-bottom:10px">Applied before any AI call, from the location report. '
        + 'Unknown values pass — noise and transit data have gaps outside towns.</p>'
        + '<div class="fields">'
        + critNumber('Max road noise (day)', 'max_road_noise_db', 'dB',
                     'WHO guideline 53, Swiss residential limit 60. 58 is a good bar for a quiet flat.')
        + '</div>'
        + '<div class="fgroup"><div class="eyebrow">Minimum public transport class</div>'
        + critChips('min_oev_class', { A: 'A · very good', B: 'B · good', C: 'C · medium', D: 'D · basic' })
        + '<div class="hint" style="margin-top:6px">Click again to clear. Commute limits are set per place above.</div></div>'
        + '</div>'

        + '<div class="card" style="margin-top:14px"><h3>Judgement</h3>'
        + '<div class="fields">'
        + critNumber('Min score', 'min_score', '/ 100', '50 is an ordinary acceptable flat, 75 worth calling about today.')
        + field('Min value factor', 'min_value_factor', 'number', 'Fair price ÷ asking. Leave empty to judge on score alone; 1.0 means at least fairly priced.')
        + '</div>'
        + critToggle('Analyse photos', 'image_analysis',
                     'One vision call per listing that clears the limits. Needs a photo model in Settings → Real estate.', true)
        + '</div>'

        + '<div class="card" style="margin-top:14px"><h3>Extra questions</h3>'
        + '<p class="hint" style="margin-bottom:12px">Yes/no questions the model answers per listing. '
        + 'Phrase each so that <b>yes means keep it</b>.</p>'
        + '<div id="filter-questions">' + filterQuestions() + '</div></div>'

        + '<div class="card" style="margin-top:14px"><h3>Sources</h3>' + homeSources() + '</div>';

    buildEditorMap('hunt-editor-map', c, () => pushCriteria());
}

// ─── Creating a hunt ───────────────────────────────────────

function newHuntDialog() {
    const modal = document.getElementById('modal');
    modal.innerHTML = '<h3>New hunt</h3>'
        + '<div class="field" style="margin-top:12px"><label for="new-hunt-name">Name</label>'
        + '<input id="new-hunt-name" placeholder="e.g. 3.5 rooms near ETH"></div>'
        + '<div class="kind-pick">'
        + '<button class="kind-option" onclick="createHunt(\'goods\')"><b>Goods</b>'
        + '<span>Second-hand items on tutti, ricardo and anibis, found by search terms and priced against resale value.</span></button>'
        + '<button class="kind-option" onclick="createHunt(\'property\')"><b>Home</b>'
        + '<span>Flats, houses and WG rooms on Flatfox, RealAdvisor and tutti, found by place and judged on location, price per m² and photos.</span></button>'
        + '</div>'
        + '<div class="row" style="justify-content:flex-end;margin-top:14px">'
        + '<button class="btn tertiary" onclick="closeModal()">Cancel</button></div>';
    document.getElementById('backdrop').hidden = false;
    setTimeout(() => document.getElementById('new-hunt-name').focus(), 0);
}

async function createHunt(kind) {
    const name = document.getElementById('new-hunt-name').value.trim()
        || (kind === 'property' ? 'New home hunt' : 'New hunt');
    const body = kind === 'property'
        ? { name, kind, platforms: ['flatfox', 'realadvisor', 'tutti'],
            property_criteria: { offer_type: 'rent', categories: ['apartment'] } }
        : { name, platforms: ['tutti'] };
    const created = await (await fetch(API + '/api/search-items', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    })).json();
    closeModal();
    await refreshRail();
    if (created && created.id) {
        // Straight into settings: a home hunt is useless until it has an area.
        go('hunts');
        openHunt(created.id, kind === 'property' ? 'settings' : undefined);
    } else {
        renderHuntList();
    }
}
