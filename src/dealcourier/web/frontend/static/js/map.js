// Maps: a hunt's map, the detail's mini map and the area editor.
//
// Base maps and overlays come from the geo providers covering the hunt's
// listings (OpenStreetMap and Esri aerial everywhere, noise and transit
// class where the Swiss provider covers them), so nothing here knows a country.
// Leaflet loads from cdnjs; without it the list views keep working.

let map = null, pointLayer = null, heatLayer = null, fuzzLayer = null, miniMap = null, editorMap = null, editorLayer = null;
let markers = {};
let mapLayers = null;   // the layer specs the last map was built from, for the small maps
const FALLBACK = { id: 'osm', name: 'OpenStreetMap', type: 'base', max_zoom: 19,
                   url: 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
                   attribution: '&copy; OpenStreetMap contributors' };
const STAR = 'M12 2.5l2.9 6.1 6.6.8-4.9 4.6 1.3 6.6L12 17.3l-5.9 3.3 1.3-6.6-4.9-4.6 6.6-.8z';

function leafletMissing(el) {
    if (typeof L !== 'undefined') return false;
    el.innerHTML = '<div class="empty">The map library did not load (offline, or cdnjs is blocked).</div>';
    return true;
}

function tiles(spec) {
    return spec.wms_layers
        // className: see .overlay-tiles in app.css (keeps a translucent overlay
        // from washing out to white on a pale base).
        ? L.tileLayer.wms(spec.url, { layers: spec.wms_layers, format: 'image/png', transparent: true,
                                      opacity: spec.opacity || 0.55, attribution: spec.attribution,
                                      maxZoom: spec.max_zoom || 19, className: 'overlay-tiles' })
        : L.tileLayer(spec.url, { maxZoom: spec.max_zoom || 19, attribution: spec.attribution,
                                  maxNativeZoom: spec.max_native_zoom || spec.max_zoom || 19 });
}

// The first base on offer: OpenStreetMap.
function defaultBase(specs) {
    return (specs || []).find(s => s.type === 'base') || FALLBACK;
}

function destroyMaps() {
    [map, miniMap, editorMap].forEach(m => m && m.remove());
    map = miniMap = editorMap = null;
    markers = {};
}

function destroyMiniMap() {
    if (miniMap) { miniMap.remove(); miniMap = null; }
}

// The anchor sits on the diamond's centre, not the label's corner.
function anchorIcon(label) {
    return L.divIcon({ className: 'anchor-icon', html: '<span></span><b>' + esc(label) + '</b>', iconSize: null,
                       iconAnchor: [10, 9] });
}

const PRECISE = ['exact', 'address'];
// How far off a rough pin may be, in metres: a postcode's or a place's spread.
const FUZZ_M = { postcode: 1000, place: 2500 };
const fuzzRadius = precision => FUZZ_M[precision] || FUZZ_M.place;

// ─── The hunt's map ────────────────────────────────────────

async function openMap() {
    const el = document.getElementById('map');
    if (!el || leafletMissing(el)) return;
    map = L.map(el, { preferCanvas: true, zoomSnap: 0.5 }).setView([20, 0], 2);
    fuzzLayer = L.layerGroup().addTo(map);
    pointLayer = L.layerGroup().addTo(map);
    heatLayer = L.layerGroup();
    // Uncertainty areas only help once a postcode is more than a smudge.
    const gate = () => el.classList.toggle('map-far', map.getZoom() < 12);
    map.on('zoomend', gate);
    gate();
    await loadPoints(true);
}

async function loadPoints(first) {
    if (!map) return;
    const id = ws.id, data = await api('/hunts/' + id + '/items?' + itemQuery() + '&points=true');
    if (!map || !ws || ws.id !== id || data.error) return;
    if (first === true) setupLayers(data);
    pointLayer.clearLayers();
    fuzzLayer.clearLayers();
    markers = {};
    const points = data.points.slice();
    // The selected listing stays on the map while it is selected, even once
    // triage has taken it out of the view.
    const held = ws.rows.find(r => r.id === ws.sel && !points.some(p => p[0] === r.id) && r.lat != null);
    if (held) points.push([held.id, held.lat, held.lon, held.geo_precision, held.price, held.currency, held.title,
                           held.rank, held.state, held.shortlisted, held.stage]);
    const nudges = spread(points);
    points.forEach(p => addPoint(p, nudges[p[0]]));
    drawFuzz(points);
    highlightMarker();
}

// Listings on the very same spot (a postcode's centre, flats in one building)
// fan out in a sunflower around it, best ranked in the middle. The offset is
// in screen pixels, so they stay apart at every zoom.
function spread(points) {
    const groups = {}, nudges = {};
    points.forEach(p => (groups[p[1].toFixed(5) + ',' + p[2].toFixed(5)] ||= []).push(p));
    Object.values(groups).forEach(group => {
        group.sort((a, b) => (b[7] ?? -1) - (a[7] ?? -1));
        group.forEach((p, i) => {
            const r = 10 * Math.sqrt(i), a = i * 2.39996;
            nudges[p[0]] = [Math.round(r * Math.cos(a)), Math.round(r * Math.sin(a))];
        });
    });
    return nudges;
}

// One faint area per rough spot, as wide as the pin may be off.
function drawFuzz(points) {
    const seen = new Set(), renderer = fuzzLayer._renderer ||= L.svg({ padding: 0.5 });
    points.filter(p => !PRECISE.includes(p[3])).forEach(([, lat, lon, precision]) => {
        const key = lat.toFixed(5) + ',' + lon.toFixed(5) + precision;
        if (seen.has(key)) return;
        seen.add(key);
        L.circle([lat, lon], { radius: fuzzRadius(precision), renderer, className: 'fuzz', interactive: false,
                               color: token('--map-mark'), weight: 1.5, opacity: 0.7, dashArray: '6 5',
                               fillColor: token('--map-mark'), fillOpacity: 0.1 }).addTo(fuzzLayer);
    });
}

function setupLayers(data) {
    mapLayers = data.layers;
    const bases = {}, overlays = {}, base = defaultBase(data.layers);
    data.layers.forEach(s => { (s.type === 'base' ? bases : overlays)[s.name] = tiles(s); });
    (bases[base.name] || tiles(base)).addTo(map);
    const places = L.layerGroup().addTo(map);
    data.areas.forEach(a => L.circle([a.lat, a.lon], { radius: a.radius_km * 1000, color: token('--peri'), weight: 1.5,
                                                       dashArray: '6 6', fill: false, interactive: false }).addTo(places));
    // Under every listing, so a label never hides one.
    data.anchors.forEach(a => L.marker([a.lat, a.lon], { icon: anchorIcon(a.label), interactive: false,
                                                         zIndexOffset: -100000 }).addTo(places));
    L.control.layers(bases, { Listings: pointLayer, 'Location uncertainty': fuzzLayer, 'Areas and places': places,
                              'Price per m²': heatLayer, ...overlays },
                     { collapsed: true }).addTo(map);
    L.control.scale({ imperial: false }).addTo(map);
    map.on('overlayadd', e => { if (e.layer === heatLayer) loadHeat(); });
    const all = data.points.map(p => [p[1], p[2]]).concat(data.areas.map(a => [a.lat, a.lon]));
    if (all.length) map.fitBounds(L.latLngBounds(all).pad(0.1), { maxZoom: 14 });
}

// Passed, close to the bar, far below, not judged: the map's own palette.
function pointColour(rank, state) {
    if (state === 'passed') return token('--map-pass');
    if (rank == null) return token('--map-none');
    return rank >= (ws.hunt.threshold ?? 60) * 0.85 ? token('--map-near') : token('--map-far');
}

function addPoint([id, lat, lon, precision, price, currency, title, rank, state, shortlisted, stage], [dx, dy] = [0, 0]) {
    shortlisted = starred({ shortlisted, stage });
    const rough = !PRECISE.includes(precision), colour = pointColour(rank, state);
    // HTML markers stack by latitude unless told: passes over the rest, stars
    // over passes, the selected one over all.
    const lift = shortlisted ? 30000 : state === 'passed' ? 20000 : Math.round((rank || 0) * 100);
    let marker;
    if (shortlisted) {
        // Stars, so the few you care about stand out among hundreds of circles.
        marker = L.marker([lat, lon], { zIndexOffset: lift, riseOnHover: true, icon: L.divIcon({
            className: 'star-marker', iconSize: [30, 30], iconAnchor: [15 - dx, 15 - dy], tooltipAnchor: [dx, dy],
            html: '<svg viewBox="0 0 24 24" width="30" height="30" aria-hidden="true"><path d="' + STAR + '" fill="'
                + colour + '" stroke="#fff" stroke-width="1.6" stroke-linejoin="round"/></svg>' }) });
        marker._select = on => {
            const el = marker.getElement();
            if (el) el.classList.toggle('on', on);
            marker.setZIndexOffset(on ? 50000 : lift);
        };
    } else {
        // An HTML marker like the stars, not a canvas circle: it keeps its
        // size and glides with the map while zooming, where a canvas circle
        // scales with the animation and snaps back after it. A ring, not a
        // dot: the location is only known to the postcode or place.
        marker = L.marker([lat, lon], { zIndexOffset: lift, riseOnHover: true, icon: L.divIcon({
            className: 'dot-marker' + (rough ? ' rough' : ''), iconSize: [14, 14], iconAnchor: [7 - dx, 7 - dy],
            tooltipAnchor: [dx, dy], html: '<i style="background:' + colour + ';--c:' + colour + '"></i>' }) });
        marker._select = on => {
            const el = marker.getElement();
            if (el) el.classList.toggle('on', on);
            marker.setZIndexOffset(on ? 50000 : lift);
        };
    }
    marker.bindTooltip('<b>' + esc(money(price, currency)) + '</b>' + (rank != null ? ' · rank ' + num(rank, 0) : '')
                       + '<br>' + esc((title || '').slice(0, 70)), { direction: 'top', offset: [0, -6] });
    marker.on('click', () => selectItem(id));
    marker.addTo(pointLayer);
    markers[id] = marker;
}

function highlightMarker() {
    if (!map || !ws) return;
    Object.values(markers).forEach(m => m._select(false));
    const marker = markers[ws.sel];
    if (!marker) return;
    marker._select(true);
    if (!map.getBounds().pad(-0.1).contains(marker.getLatLng())) map.panTo(marker.getLatLng());
}

async function loadHeat() {
    if (heatLayer._loaded) return;
    heatLayer._loaded = true;
    const data = await api('/hunts/' + ws.id + '/heat');
    if (data.p10 == null) return;
    const lo = data.p10, hi = data.p90, [cheap, mid, dear] = ['--mint', '--peach', '--rose'].map(token);
    data.points.forEach(([lat, lon, per]) => {
        const t = Math.max(0, Math.min(1, (per - lo) / Math.max(hi - lo, 1)));
        L.circleMarker([lat, lon], { radius: 4, stroke: false, fillOpacity: 0.55, interactive: false,
                                     fillColor: t < 0.5 ? mix(cheap, mid, t * 2) : mix(mid, dear, t * 2 - 1) })
            .bindTooltip(num(per, 0) + ' per m²').addTo(heatLayer);
    });
}

function mix(a, b, t) {
    const pa = a.match(/\w\w/g).map(h => parseInt(h, 16)), pb = b.match(/\w\w/g).map(h => parseInt(h, 16));
    return '#' + pa.map((v, i) => Math.round(v + (pb[i] - v) * t).toString(16).padStart(2, '0')).join('');
}

// ─── Mini map in the detail ────────────────────────────────

function buildMiniMap(d) {
    const el = document.getElementById('mini-map');
    if (!el || leafletMissing(el)) return;
    const l = d.listing, at = [l.lat, l.lon];
    miniMap = L.map(el, { zoomControl: false, scrollWheelZoom: false }).setView(at, 15);
    tiles(defaultBase(mapLayers)).addTo(miniMap);
    if (PRECISE.includes(l.geo_precision)) {
        L.circleMarker(at, { radius: 8, color: '#fff', weight: 2, fillColor: token('--map-pass'), fillOpacity: 1 }).addTo(miniMap);
    } else {
        L.circle(at, { radius: fuzzRadius(l.geo_precision), color: token('--map-mark'), weight: 1.5, opacity: 0.6,
                       dashArray: '5 5', fillColor: token('--map-mark'), fillOpacity: 0.06 }).addTo(miniMap);
        L.circleMarker(at, { radius: 6, color: token('--map-near'), weight: 4, fillColor: '#fff', fillOpacity: 0.9 }).addTo(miniMap);
    }
    const bounds = [at];
    ((d.row.geo_report || {}).commutes || []).filter(c => c.anchor).forEach(c => {
        L.marker(c.anchor, { icon: anchorIcon(c.label + (c.minutes != null ? ' · ' + c.minutes + "'" : '')) }).addTo(miniMap);
        L.polyline([at, c.anchor], { color: token('--peri'), weight: 1.5, dashArray: '2 6', interactive: false }).addTo(miniMap);
        bounds.push(c.anchor);
    });
    if (bounds.length > 1) miniMap.fitBounds(bounds, { padding: [28, 28], maxZoom: 15 });
}

// ─── Area editor (hunt settings) ───────────────────────────

// `c`, the hunt's place criteria, is edited in place; `onChange` saves it.
function buildEditorMap(c, onChange) {
    const el = document.getElementById('editor-map');
    if (!el || leafletMissing(el)) return;
    if (editorMap) editorMap.remove();
    editorMap = L.map(el, { scrollWheelZoom: false }).setView([20, 0], 2);
    tiles(defaultBase(mapLayers)).addTo(editorMap);
    editorLayer = L.layerGroup().addTo(editorMap);
    drawEditor(c, onChange, true);
}

function drawEditor(c, onChange, fit) {
    if (!editorMap) return;
    editorLayer.clearLayers();
    const points = [];
    const drag = (target, marker, circle) => {
        if (circle) marker.on('drag', e => circle.setLatLng(e.latlng));
        marker.on('dragend', e => {
            const ll = e.target.getLatLng();
            target.lat = +ll.lat.toFixed(5);
            target.lon = +ll.lng.toFixed(5);
            onChange();
        });
    };
    (c.areas || []).forEach(area => {
        const circle = L.circle([area.lat, area.lon], { radius: area.radius_km * 1000, color: token('--peri'),
                                                        weight: 2, fillOpacity: 0.08 }).addTo(editorLayer);
        drag(area, L.marker([area.lat, area.lon], { draggable: true, title: 'Drag to move ' + area.label })
            .addTo(editorLayer), circle);
        points.push(...[circle.getBounds().getSouthWest(), circle.getBounds().getNorthEast()]);
    });
    (c.anchors || []).forEach(anchor => {
        drag(anchor, L.marker([anchor.lat, anchor.lon], { draggable: true, icon: anchorIcon(anchor.label) }).addTo(editorLayer));
        points.push(L.latLng(anchor.lat, anchor.lon));
    });
    if (fit && points.length) editorMap.fitBounds(L.latLngBounds(points).pad(0.15), { maxZoom: 13 });
}
