// Maps for the Homes screen: the big map, the detail mini-map, and the area
// picker in the home-hunt editor.
//
// Base maps and overlays come from the federal geoportal (swisstopo tiles,
// BAFU noise, ARE transit-quality classes), which are free to use with
// attribution and cover exactly the country the listings are in. OpenStreetMap
// is offered as a fallback base. Leaflet is loaded from cdnjs; if it fails to
// load, the list view keeps working and the map says why it is empty.

let homeMap = null;
let homeMarkers = null;
let homeMarkerById = {};
let homeHuntLayer = null;
let priceLayer = null;
let miniMap = null;
let homeMapFitted = false;

const SWISSTOPO = 'https://wmts.geo.admin.ch/1.0.0/{layer}/default/current/3857/{z}/{x}/{y}.{ext}';
const SWISSTOPO_ATTR = '&copy; <a href="https://www.swisstopo.admin.ch/" target="_blank" rel="noopener">swisstopo</a>';

function swisstopo(layer, ext, extra) {
    return L.tileLayer(SWISSTOPO.replace('{layer}', layer).replace('{ext}', ext || 'jpeg'), {
        maxZoom: 19, maxNativeZoom: layer.includes('swissimage') ? 20 : 18,
        attribution: SWISSTOPO_ATTR, ...(extra || {}),
    });
}

function federalOverlay(layer, attribution) {
    return L.tileLayer.wms('https://wms.geo.admin.ch/', {
        layers: layer, format: 'image/png', transparent: true, opacity: 0.55,
        attribution, maxZoom: 19,
        // See .overlay-tiles in app.css: without it Leaflet's tile blending
        // washes a translucent overlay out to nearly white on a pale base map.
        className: 'overlay-tiles',
    });
}

function leafletMissing(el) {
    if (typeof L !== 'undefined') return false;
    el.innerHTML = '<div class="empty">The map library did not load (offline, or cdnjs is '
        + 'blocked). The list view still works.</div>';
    return true;
}

function ensureHomeMap() {
    const el = document.getElementById('home-map');
    if (homeMap) {
        setTimeout(() => homeMap.invalidateSize(), 0);
        return;
    }
    if (leafletMissing(el)) return;

    homeMap = L.map(el, { preferCanvas: true, zoomSnap: 0.5 }).setView([47.37, 8.54], 11);
    const bases = {
        'swisstopo colour': swisstopo('ch.swisstopo.pixelkarte-farbe'),
        'swisstopo grey': swisstopo('ch.swisstopo.pixelkarte-grau'),
        'Aerial (SWISSIMAGE)': swisstopo('ch.swisstopo.swissimage'),
        'OpenStreetMap': L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
            maxZoom: 19,
            attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors',
        }),
    };
    // Grey by default: coloured markers read against it, and the colour map's
    // own greens and reds compete with the score colours.
    bases['swisstopo grey'].addTo(homeMap);

    homeMarkers = L.layerGroup().addTo(homeMap);
    homeHuntLayer = L.layerGroup().addTo(homeMap);
    priceLayer = L.layerGroup();

    const overlays = {
        'Homes': homeMarkers,
        'Search areas & places': homeHuntLayer,
        'Price per m² (all listings)': priceLayer,
        'Road noise (day)': federalOverlay('ch.bafu.laerm-strassenlaerm_tag', '&copy; BAFU'),
        'Road noise (night)': federalOverlay('ch.bafu.laerm-strassenlaerm_nacht', '&copy; BAFU'),
        'Rail noise (day)': federalOverlay('ch.bafu.laerm-bahnlaerm_tag', '&copy; BAFU'),
        'Public transport class': federalOverlay('ch.are.gueteklassen_oev', '&copy; ARE'),
    };
    L.control.layers(bases, overlays, { collapsed: true }).addTo(homeMap);
    L.control.scale({ imperial: false }).addTo(homeMap);
    homeMap.on('overlayadd', e => { if (e.layer === priceLayer) loadPriceLayer(); });
    homeMap.on('overlayadd overlayremove', updateLegend);

    const legend = L.control({ position: 'bottomleft' });
    legend.onAdd = () => {
        const div = L.DomUtil.create('div', 'map-legend');
        div.id = 'map-legend';
        return div;
    };
    legend.addTo(homeMap);
    updateLegend();
    drawHuntGeometry();
}

function updateLegend() {
    const el = document.getElementById('map-legend');
    if (!el) return;
    const sw = (c, ring) => '<i style="background:' + c + (ring ? ';box-shadow:0 0 0 2px ' + ring : '') + '"></i>';
    let html = '<div>' + sw(token('--mint')) + 'score 70+</div>'
        + '<div>' + sw(token('--peach')) + '50–69</div>'
        + '<div>' + sw(token('--rose')) + 'below 50</div>'
        + '<div>' + sw(token('--faint')) + 'not judged</div>'
        + '<div><svg class="legend-star" viewBox="0 0 24 24" aria-hidden="true"><path d="' + STAR_PATH
        + '" fill="' + token('--sec') + '"/></svg>shortlisted</div>'
        + '<div class="muted">size = value factor · dashed = approximate location</div>';
    if (homeMap && homeMap.hasLayer(priceLayer) && priceLayer._range) {
        const [lo, hi] = priceLayer._range;
        html += '<div class="price-scale"><span>' + lo + '</span><b></b><span>' + hi + ' CHF/m²</span></div>';
    }
    el.innerHTML = html;
}

function renderHomeMap() {
    if (!homeMap) return;
    homeMarkers.clearLayers();
    homeMarkerById = {};
    // Draw from the same filtered set as the list, plus anything beyond the
    // first page -- the map wants every match, not the first 200.
    const p = homeQuery();
    fetch(API + '/api/properties/map?' + p.toString())
        .then(r => r.json())
        .then(data => {
            homeMarkers.clearLayers();
            homeMarkerById = {};
            const points = data.points || [];
            points.slice().reverse().forEach(addHomeMarker); // best on top
            if (!homeMapFitted && points.length) {
                homeMap.fitBounds(L.latLngBounds(points.map(pt => [pt.lat, pt.lon])).pad(0.1), { maxZoom: 14 });
                homeMapFitted = true;
            }
            highlightMarker();
        })
        .catch(() => {});
}

const STAR_PATH = 'M12 2.5l2.9 6.1 6.6.8-4.9 4.6 1.3 6.6L12 17.3l-5.9 3.3 1.3-6.6-4.9-4.6 6.6-.8z';

// Shortlisted homes are stars, so the few you care about stand out among
// hundreds of circles. They are DOM markers rather than canvas circles --
// canvas markers can only be circles -- which is affordable because a
// shortlist is short. They live in Leaflet's marker pane, above the circles.
function starMarker(pt, approximate) {
    const size = 32;
    const icon = L.divIcon({
        className: 'star-marker',
        iconSize: [size, size],
        iconAnchor: [size / 2, size / 2],
        html: '<svg viewBox="0 0 24 24" width="' + size + '" height="' + size + '" aria-hidden="true">'
            + '<path d="' + STAR_PATH + '" fill="' + homeScoreColour(pt) + '"'
            + ' fill-opacity="' + (approximate ? 0.55 : 1) + '"'
            + ' stroke="' + token('--bg') + '" stroke-width="1.6" stroke-linejoin="round"'
            + (approximate ? ' stroke-dasharray="2 2"' : '') + '/></svg>',
    });
    const marker = L.marker([pt.lat, pt.lon], { icon, riseOnHover: true, zIndexOffset: 500 });
    marker._select = on => {
        const el = marker.getElement();
        if (el) el.classList.toggle('on', on);
        marker.setZIndexOffset(on ? 1000 : 500);
    };
    return marker;
}

function addHomeMarker(pt) {
    const approximate = pt.precision !== 'exact' && pt.precision !== 'address';
    const vf = pt.vf || 1;
    let marker;
    if (pt.shortlisted) {
        marker = starMarker(pt, approximate);
    } else {
        marker = L.circleMarker([pt.lat, pt.lon], {
            radius: Math.max(5, Math.min(13, 4 + vf * 4)),
            color: token('--bg'), weight: 1.5,
            fillColor: homeScoreColour(pt), fillOpacity: approximate ? 0.45 : 0.9,
            dashArray: approximate ? '3 3' : null,
        });
        const base = { weight: 1.5, color: token('--bg') };
        marker._select = on => {
            marker.setStyle(on ? { weight: 3.5, color: token('--ink') } : base);
            if (on) marker.bringToFront();
        };
    }
    marker.bindTooltip(
        '<b>' + chf(pt.price) + ' CHF</b>' + (pt.rooms ? ' · ' + pt.rooms + ' rm' : '')
        + (pt.area ? ' · ' + Math.round(pt.area) + ' m²' : '')
        + (pt.score != null ? ' · score ' + Math.round(pt.score) : '')
        + (pt.commute != null ? ' · ' + pt.commute + ' min' : '')
        + '<br>' + esc(pt.title).slice(0, 70), { direction: 'top', offset: [0, -6] });
    marker.on('click', () => selectHome(pt.id));
    marker.addTo(homeMarkers);
    homeMarkerById[pt.id] = marker;
}

function highlightMarker() {
    Object.values(homeMarkerById).forEach(m => m._select(false));
    const marker = homeMarkerById[selectedHomeId];
    if (!marker) return;
    marker._select(true);
    if (homeMap && !homeMap.getBounds().pad(-0.1).contains(marker.getLatLng())) {
        homeMap.panTo(marker.getLatLng());
    }
}

async function loadPriceLayer() {
    if (priceLayer._loaded) return;
    priceLayer._loaded = true;
    // Rent flats are the bulk of what is collected and what the heat is for.
    const data = await (await fetch(API + '/api/properties/heat?offer_type=rent&category=apartment')).json();
    const lo = data.p10, hi = data.p90;
    if (lo == null) return;
    priceLayer._range = [Math.round(lo), Math.round(hi)];
    const cheap = token('--mint'), mid = token('--peach'), dear = token('--rose');
    (data.points || []).forEach(([lat, lon, per]) => {
        const t = Math.max(0, Math.min(1, (per - lo) / Math.max(hi - lo, 1)));
        L.circleMarker([lat, lon], {
            radius: 4, stroke: false, fillOpacity: 0.55,
            fillColor: t < 0.5 ? mix(cheap, mid, t * 2) : mix(mid, dear, (t - 0.5) * 2),
            interactive: false,
        }).addTo(priceLayer);
    });
    updateLegend();
}

// Blend two #rrggbb colours.
function mix(a, b, t) {
    const pa = a.match(/\w\w/g).map(h => parseInt(h, 16));
    const pb = b.match(/\w\w/g).map(h => parseInt(h, 16));
    return '#' + pa.map((v, i) => Math.round(v + (pb[i] - v) * t).toString(16).padStart(2, '0')).join('');
}

function anchorIcon(label) {
    return L.divIcon({
        className: 'anchor-icon',
        html: '<span>★</span><b>' + esc(label) + '</b>',
        iconSize: null,
    });
}

async function drawHuntGeometry() {
    if (!homeHuntLayer) return;
    homeHuntLayer.clearLayers();
    let items = [];
    try { items = await (await fetch(API + '/api/search-items')).json(); } catch (e) { return; }
    items.filter(i => i.kind === 'property' && i.enabled).forEach(item => {
        const c = item.property_criteria || {};
        (c.areas || []).forEach(a => {
            L.circle([a.lat, a.lon], {
                radius: a.radius_km * 1000, color: token('--peri'), weight: 1.5,
                dashArray: '6 6', fill: false, interactive: false,
            }).addTo(homeHuntLayer);
        });
        (c.anchors || []).forEach(a => {
            L.marker([a.lat, a.lon], { icon: anchorIcon(a.label), interactive: false }).addTo(homeHuntLayer);
        });
    });
}

// ─── Mini map in the detail pane ───────────────────────────

function destroyMiniMap() {
    if (miniMap) { miniMap.remove(); miniMap = null; }
}

function buildMiniMap(d) {
    const el = document.getElementById('home-mini-map');
    if (!el) return;
    if (d.latitude == null) {
        el.innerHTML = '<div class="empty" style="padding:30px 10px">Location unknown.</div>';
        return;
    }
    if (leafletMissing(el)) return;
    miniMap = L.map(el, { zoomControl: false, attributionControl: true, scrollWheelZoom: false })
        .setView([d.latitude, d.longitude], 15);
    swisstopo('ch.swisstopo.pixelkarte-farbe').addTo(miniMap);
    const approximate = d.geo_precision !== 'exact' && d.geo_precision !== 'address';
    if (approximate) {
        L.circle([d.latitude, d.longitude], { radius: 600, color: token('--peach'), weight: 1.5, dashArray: '4 4' }).addTo(miniMap);
    } else {
        L.circleMarker([d.latitude, d.longitude], {
            radius: 8, color: token('--bg'), weight: 2, fillColor: homeScoreColour(d), fillOpacity: 1,
        }).addTo(miniMap);
    }
    const bounds = [[d.latitude, d.longitude]];
    ((d.geo_report || {}).commutes || []).forEach(c => {
        if (!c.anchor) return;
        L.marker(c.anchor, { icon: anchorIcon(c.label + (c.minutes != null ? ' · ' + c.minutes + "'" : '')) }).addTo(miniMap);
        L.polyline([[d.latitude, d.longitude], c.anchor], {
            color: token('--peri'), weight: 1.5, dashArray: '2 6', interactive: false,
        }).addTo(miniMap);
        bounds.push(c.anchor);
    });
    if (bounds.length > 1) miniMap.fitBounds(bounds, { padding: [28, 28], maxZoom: 15 });
}

// ─── Area picker for the home-hunt editor ──────────────────

let editorMap = null;
let editorLayer = null;

function destroyEditorMap() {
    if (editorMap) { editorMap.remove(); editorMap = null; }
}

// `criteria` is edited in place; `onChange` persists it.
function buildEditorMap(elId, criteria, onChange) {
    destroyEditorMap();
    const el = document.getElementById(elId);
    if (!el || leafletMissing(el)) return;
    editorMap = L.map(el, { scrollWheelZoom: false }).setView([46.8, 8.23], 8);
    swisstopo('ch.swisstopo.pixelkarte-grau').addTo(editorMap);
    editorLayer = L.layerGroup().addTo(editorMap);
    drawEditorGeometry(criteria, onChange, true);
}

function drawEditorGeometry(criteria, onChange, fit) {
    if (!editorMap) return;
    editorLayer.clearLayers();
    const bounds = [];
    (criteria.areas || []).forEach(area => {
        const circle = L.circle([area.lat, area.lon], {
            radius: area.radius_km * 1000, color: token('--peri'), weight: 2, fillOpacity: 0.08,
        }).addTo(editorLayer);
        // Drag the centre to move the area; the circle follows live.
        const handle = L.marker([area.lat, area.lon], { draggable: true, title: 'Drag to move ' + area.label })
            .addTo(editorLayer);
        handle.on('drag', e => circle.setLatLng(e.latlng));
        handle.on('dragend', e => {
            const ll = e.target.getLatLng();
            area.lat = +ll.lat.toFixed(5);
            area.lon = +ll.lng.toFixed(5);
            onChange();
        });
        bounds.push(circle.getBounds());
    });
    (criteria.anchors || []).forEach(anchor => {
        const m = L.marker([anchor.lat, anchor.lon], { draggable: true, icon: anchorIcon(anchor.label) })
            .addTo(editorLayer);
        m.on('dragend', e => {
            const ll = e.target.getLatLng();
            anchor.lat = +ll.lat.toFixed(5);
            anchor.lon = +ll.lng.toFixed(5);
            onChange();
        });
        bounds.push(L.latLngBounds([[anchor.lat, anchor.lon], [anchor.lat, anchor.lon]]));
    });
    if (fit && bounds.length) {
        const all = bounds.reduce((acc, b) => acc.extend(b), L.latLngBounds(bounds[0].getSouthWest(), bounds[0].getNorthEast()));
        editorMap.fitBounds(all.pad(0.15), { maxZoom: 13 });
    }
}
