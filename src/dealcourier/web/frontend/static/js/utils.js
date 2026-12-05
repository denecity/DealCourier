// Small helpers every screen shares. Loaded first.

// Listing URLs come from scraped third-party markup, so they are attacker
// influenced. Anything that isn't a plain http(s) URL is dropped rather than
// escaped -- `javascript:` in an href executes on click, and escaping alone
// wouldn't stop it.
function safeUrl(u) {
    if (typeof u !== 'string') return '';
    try {
        const parsed = new URL(u, window.location.origin);
        return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? esc(parsed.href) : '';
    } catch (e) {
        return '';
    }
}

// Quotes too: most of what is escaped lands inside an attribute.
function esc(s) {
    if (s == null) return '';
    return String(s).replace(/[&<>"']/g, c =>
        ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

// JSON in, JSON out, never throws: a failed call answers {error}.
async function api(path, method, body) {
    try {
        const res = await fetch('/api' + path, method ? {
            method, headers: { 'Content-Type': 'application/json' },
            body: body === undefined ? undefined : JSON.stringify(body),
        } : undefined);
        return await res.json();
    } catch (e) {
        return { error: e.message };
    }
}

// The server sends naive UTC datetimes; without a zone the browser would
// read them as local time.
function parseUtc(s) {
    if (!s) return null;
    const d = new Date(/[Zz]$|[+-]\d{2}:?\d{2}$/.test(s) ? s : s + 'Z');
    return isNaN(d.getTime()) ? null : d;
}

function duration(hours) {
    const h = Math.abs(hours);
    return h < 1 ? Math.max(0, Math.round(h * 60)) + 'm' : h < 48 ? Math.round(h) + 'h' : Math.round(h / 24) + 'd';
}

// "2h ago" scans faster than a timestamp when checking whether something ran.
function relativeTime(iso) {
    const d = parseUtc(iso);
    if (!d) return '—';
    const hours = (Date.now() - d.getTime()) / 3600000;
    if (hours < 0) return 'in ' + duration(hours);
    return hours < 0.0125 ? 'just now' : duration(hours) + ' ago';
}

function clock(seconds) {
    if (seconds < 60) return seconds + 's';
    const m = Math.floor(seconds / 60);
    if (m < 60) return m + 'm ' + String(seconds % 60).padStart(2, '0') + 's';
    return Math.floor(m / 60) + 'h ' + String(m % 60).padStart(2, '0') + 'm';
}

// Prices carry their own currency, and numbers follow the viewer's locale,
// not a hard-coded CHF with Swiss apostrophes (v3 §5).
const LOCALE = navigator.language || undefined;

function money(value, currency, period) {
    if (value == null) return '—';
    let text;
    try {
        text = new Intl.NumberFormat(LOCALE, { style: 'currency', currency: currency || 'CHF',
                                               maximumFractionDigits: 0 }).format(value);
    } catch (e) {
        text = Math.round(value) + ' ' + (currency || '');
    }
    return text + ({ month: '/mo', year: '/yr', hour: '/h' }[period] || '');
}

function num(value, digits) {
    return value == null ? '—'
        : new Intl.NumberFormat(LOCALE, { maximumFractionDigits: digits ?? 1 }).format(value);
}

// A column's value as rows and facts show it, by the unit the server gave it.
function fmt(col, value, row) {
    if (value == null || value === '') return '—';
    if (col.type === 'bool') return value ? 'yes' : 'no';
    if (col.type === 'text') return String(value);
    const unit = col.unit;
    if (unit === 'money') return money(value, row && row.currency);
    if (unit === '×') return num(value, 2) + '×';
    if (unit === 'min') return Math.round(value) + ' min';
    if (unit === '%') return Math.round(value) + '%';
    if (unit === 'days') return '1 in ' + num(value, 0) + ' days';
    return num(value, col.decimals ?? 1) + (unit ? ' ' + unit : '');
}

// A hunt metric's value (pipeline/metrics) as the listing card shows it.
function metricText(m, listing) {
    const v = m.value;
    if (v == null || v === '') return '—';
    if (m.type === 'bool') return v ? 'yes' : 'no';
    if (m.type === 'choice' || m.type === 'text') return String(v);
    if (m.unit === 'money') return money(v, listing && listing.currency);
    const text = num(v, m.decimals ?? (m.type === 'score' ? 0 : 1));
    return m.unit ? text + (['×', '%'].includes(m.unit) ? '' : ' ') + m.unit : text;
}

// good / bad / '': a failed gate is bad; else the bands its "better" sets.
function metricTone(m) {
    if (m.gate === 'fail') return 'bad';
    if (typeof m.value !== 'number' || !m.better) return '';
    const lower = m.better === 'lower', v = m.value;
    if (m.good != null && (lower ? v <= m.good : v >= m.good)) return 'good';
    if (m.bad != null && (lower ? v >= m.bad : v <= m.bad)) return 'bad';
    return '';
}

// A metric's pass rule in words: "≤ 35", "must be yes", "one of A, B".
function passText(m) {
    const p = m.pass;
    if (!p) return '';
    if (p.is !== undefined) return 'must be ' + (p.is ? 'yes' : 'no');
    if (p.in) return 'one of ' + p.in.join(', ');
    return [p.min != null ? '≥ ' + num(p.min, 2) : '', p.max != null ? '≤ ' + num(p.max, 2) : ''].filter(Boolean).join(', ');
}

function humanize(key) {
    const s = String(key).replace(/_/g, ' ');
    return s.charAt(0).toUpperCase() + s.slice(1);
}

function toggleIn(list, value) {
    const i = list.indexOf(value);
    if (i >= 0) list.splice(i, 1); else list.push(value);
}

// role="switch" buttons: the class and aria-checked always move together.
function switchHtml(on, label, onclick) {
    return '<button class="toggle' + (on ? ' on' : '') + '" role="switch" aria-checked="' + !!on + '"'
        + ' aria-label="' + esc(label) + '" onclick="' + onclick + '"></button>';
}

function setToggle(button, on) {
    if (!button) return on;
    button.classList.toggle('on', on);
    button.setAttribute('aria-checked', on);
    return on;
}

// options: [[value, label]]; handler: a function name called with the value.
function chips(options, selected, handler) {
    return '<div class="fchips">' + options.map(([value, label]) =>
        '<button class="chip' + (selected.includes(value) ? ' on' : '') + '"'
        + ' onclick="' + handler + '(' + esc(JSON.stringify(value)) + ')">' + esc(label) + '</button>').join('')
        + '</div>';
}

function thumbHtml(src) {
    const url = safeUrl(src);
    return url ? '<img class="thumb" loading="lazy" decoding="async" alt="" src="' + url + '"'
                 + ' onerror="this.removeAttribute(\'src\')">' : '<div class="thumb"></div>';
}

// CSS tokens, read at use time so a theme switch recolours the map too.
function token(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

const timers = {};
function later(key, ms, fn) {
    clearTimeout(timers[key]);
    timers[key] = setTimeout(fn, ms);
}

// Per-viewer conveniences only (a filter, a tab); the browser may refuse.
function remember(key, value) {
    try {
        if (value === undefined) return JSON.parse(localStorage.getItem(key) || 'null');
        localStorage.setItem(key, JSON.stringify(value));
    } catch (e) { return null; }
}

function isPhone() { return window.matchMedia('(max-width: 760px)').matches; }

function openModal(html) {
    document.getElementById('modal').innerHTML = html;
    document.getElementById('backdrop').hidden = false;
    const first = document.querySelector('#modal input, #modal textarea, #modal button');
    if (first) setTimeout(() => first.focus(), 0);
}

function closeModal() { document.getElementById('backdrop').hidden = true; }
