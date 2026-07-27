// Theme picker. config.yaml is the source of truth;
// localStorage is only a pre-paint cache.

// ─── THEMES ──────────────────────────────────────────
// Labels only. The authoritative list of *valid* ids is VALID_THEMES in
// config.py, returned by GET /api/theme — initThemePicker() intersects the
// two, so adding a theme server-side can't leave the picker stale, and a
// label here for a theme the server dropped is simply ignored.
const THEME_LABELS = [
    ['midnight',    '\u{1F319} Midnight'],
    ['daylight',    '\u{2600}\u{FE0F} Daylight'],
    ['vaporwave',   '\u{1F300} Vaporwave'],
    ['cottoncandy', '\u{1F338} Cotton Candy'],
    ['matrix',      '\u{1F4BB} Matrix'],
    ['sepia',       '\u{1F4DC} Sepia'],
    ['cyberpunk',   '\u{26A1} Cyberpunk'],
    ['abyss',       '\u{1F30A} Abyss'],
];

// Paint a theme and cache it locally. Does NOT persist to the server — use
// setTheme() for a user-initiated change.
function applyTheme(id) {
    document.documentElement.dataset.theme = id;
    try { localStorage.setItem('dc-theme', id); } catch (e) {}
    const sel = document.getElementById('theme-picker');
    if (sel && sel.value !== id) sel.value = id;
}

// User picked a theme: paint immediately, then persist to config.yaml so the
// choice follows them to other browsers and machines.
async function setTheme(id) {
    applyTheme(id);
    try {
        const res = await fetch(API + '/api/theme', {
            method: 'PUT', headers: {'Content-Type':'application/json'},
            body: JSON.stringify({ theme: id })
        });
        const data = await res.json();
        if (data.error) console.warn('Theme not saved to config:', data.error);
    } catch (e) {
        console.warn('Theme not saved to config:', e);
    }
}

// Populated from the server; falls back to the local labels when offline.
let THEMES = THEME_LABELS;

function labelFor(id) {
    const hit = THEME_LABELS.find(t => t[0] === id);
    return hit ? hit[1] : id;
}

async function initThemePicker() {
    let cached = 'midnight';
    try { cached = localStorage.getItem('dc-theme') || 'midnight'; } catch (e) {}
    applyTheme(cached);

    let active = cached;
    try {
        // config.yaml is the source of truth for both the valid ids and the
        // current selection — another browser may have changed it since last visit.
        const data = await (await fetch(API + '/api/theme')).json();
        if (Array.isArray(data.valid) && data.valid.length) {
            THEMES = data.valid.map(id => [id, labelFor(id)]);
        }
        if (data.theme) active = data.theme;
    } catch (e) { /* offline — keep the built-in labels and cached theme */ }

    if (!THEMES.some(t => t[0] === active)) active = THEMES[0][0];

    const sel = document.getElementById('theme-picker');
    sel.innerHTML = THEMES.map(([id, label]) =>
        '<option value="' + esc(id) + '">' + esc(label) + '</option>'
    ).join('');
    applyTheme(active);
}
