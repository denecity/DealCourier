// Small helpers shared across panels.

// ─── UTILS ──────────────────────────────────────
// Listing URLs come from scraped third-party markup, so they are attacker
// influenced. Anything that isn't a plain http(s) URL is dropped rather than
// escaped -- `javascript:` in an href executes on click, and escaping alone
// wouldn't stop it.
function safeUrl(u) {
    if (typeof u !== 'string') return '';
    try {
        const parsed = new URL(u, window.location.origin);
        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
        return esc(parsed.href);
    } catch (e) {
        return '';
    }
}

// Triage actions shared by Deals and Homes. Unpass is not dismiss: dismissing
// hides a listing from the queue, unpassing corrects the model's verdict
// (passed -> not passed) and keeps the listing stored and findable under the
// "Unpassed" chip, from where Re-pass undoes it.
const TRIAGE_BODY = {
    shortlist: { shortlisted: true },
    unshortlist: { shortlisted: false },
    dismiss: { dismissed: true },
    unpass: { unpassed: true },
    repass: { unpassed: false },
};

// Undoing something is a correction to the item in front of you, so the
// selection stays put. Everything else is triage, which is a stream: move on.
const UNDO_ACTIONS = ['unshortlist', 'repass'];

function shortlistButton(d, handler) {
    const action = d.shortlisted ? 'unshortlist' : 'shortlist';
    return '<button class="btn ' + (d.shortlisted ? 'tertiary' : 'primary') + '"'
        + ' onclick="' + handler + '(' + d.id + ', \'' + action + '\')"'
        + (d.shortlisted ? ' title="Remove it from the shortlist"' : '') + '>'
        + (d.shortlisted ? '★ Unshortlist' : 'Shortlist') + '</button>';
}

function toggleShortlistAction(d) { return d.shortlisted ? 'unshortlist' : 'shortlist'; }

// Copy the server's answer onto the local row, so the queue can decide
// whether the row still belongs without a refetch.
function applyTriage(d, res) {
    if (!d || !res || res.error) return;
    d.shortlisted = res.shortlisted;
    d.dismissed = res.dismissed;
    d.passed_filters = res.passed;
    d.unpassed = res.unpassed;
}

// Does a row still belong under the active verdict chips after a triage
// action? Only the verdicts triage can change are re-checked; the rest are
// properties of the listing the server already filtered on.
function matchesVerdicts(d, verdicts) {
    if (d.dismissed && !verdicts.includes('dismissed')) return false;
    if (!verdicts.length) return true;
    return verdicts.some(v =>
        v === 'passed' ? d.passed_filters
        : v === 'shortlisted' ? d.shortlisted
        : v === 'unpassed' ? d.unpassed
        : v === 'dismissed' ? d.dismissed
        : v === 'near_miss' ? !d.passed_filters && !d.unpassed
        : true);
}

// Run a triage action against `list`, returning [newList, idToSelect].
async function runTriage(list, id, action, verdicts) {
    let res;
    try {
        res = await (await fetch(API + '/api/listings/' + id + '/triage', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(TRIAGE_BODY[action]),
        })).json();
    } catch (e) {
        return [list, id];
    }
    if (!res || res.error) return [list, id];
    const index = list.findIndex(x => x.id === id);
    applyTriage(list[index], res);
    const stay = UNDO_ACTIONS.includes(action);
    const after = list.slice(index + 1).concat(list.slice(0, index).reverse());
    const kept = list.filter(x => matchesVerdicts(x, verdicts));
    const keptIds = new Set(kept.map(x => x.id));
    let select = (stay && keptIds.has(id)) ? id : (after.find(x => keptIds.has(x.id)) || {}).id;
    return [kept, select == null ? null : select];
}

function unpassButton(d, handler) {
    if (d.unpassed) {
        return '<button class="btn tertiary" onclick="' + handler + '(' + d.id + ', \'repass\')"'
            + ' title="Undo: restore the model\'s pass">Re-pass</button>';
    }
    if (!d.passed_filters) return '';
    return '<button class="btn tertiary" onclick="' + handler + '(' + d.id + ', \'unpass\')"'
        + ' title="The model passed this but should not have. Keeps the listing, removes the pass.">'
        + 'Unpass</button>';
}

function esc(s) {
    if (!s) return '';
    const d = document.createElement('div');
    d.textContent = s;
    return d.innerHTML;
}

// Backend emits naive UTC datetimes via .isoformat(); append Z so the
// browser parses them as UTC rather than local time.
function parseUtc(s) {
    if (!s) return null;
    const hasTz = /[Zz]$|[+-]\d{2}:?\d{2}$/.test(s);
    const d = new Date(hasTz ? s : s + 'Z');
    return isNaN(d.getTime()) ? null : d;
}

function hoursBetween(fromIso, toIso) {
    const f = parseUtc(fromIso);
    const t = parseUtc(toIso);
    if (!f || !t) return null;
    return (t.getTime() - f.getTime()) / 3600000;
}

function formatDuration(h) {
    if (h == null) return '-';
    const abs = Math.abs(h);
    if (abs < 1) return Math.max(0, Math.round(abs * 60)) + 'm';
    if (abs < 48) return Math.round(abs) + 'h';
    return Math.round(abs / 24) + 'd';
}

// ─── Relative time ──────────────────────────────────────
// "2h ago" scans faster than a full timestamp when you're checking whether the
// last cycle ran. The absolute value stays available as a title attribute.
function relativeTime(iso) {
    const d = parseUtc(iso);
    if (!d) return '-';
    const seconds = (Date.now() - d.getTime()) / 1000;
    if (seconds < 0) return 'in ' + formatDuration(-seconds / 3600);
    if (seconds < 45) return 'just now';
    if (seconds < 3600) return Math.round(seconds / 60) + 'm ago';
    if (seconds < 172800) return Math.round(seconds / 3600) + 'h ago';
    return Math.round(seconds / 86400) + 'd ago';
}

// ─── Sortable tables ──────────────────────────────────────
// Clicking a header sorts by that column; clicking again flips direction.
// Shared by the Scrape Runs and Products tables.

function nextSort(current, key) {
    if (!key) return current;                       // non-sortable column
    if (current.key === key) {
        return { key, dir: current.dir === 'asc' ? 'desc' : 'asc' };
    }
    return { key, dir: 'desc' };                    // new column starts descending
}

function sortableHeader(key, label, state, handler) {
    if (!key) return '<th>' + esc(label) + '</th>';
    const active = state.key === key;
    const ariaSort = active ? (state.dir === 'asc' ? 'ascending' : 'descending') : 'none';
    return '<th class="sortable" role="columnheader" aria-sort="' + ariaSort + '"'
        + ' tabindex="0" onclick="' + handler + "('" + key + "')\""
        + ' onkeydown="if(event.key===\'Enter\'||event.key===\' \'){event.preventDefault();'
        + handler + "('" + key + "');}\">" + esc(label) + '</th>';
}

function sortRows(rows, state) {
    const { key, dir } = state;
    const factor = dir === 'asc' ? 1 : -1;
    return [...rows].sort((a, b) => {
        let x = a[key], y = b[key];
        // Nulls always sort last, whichever direction is active.
        if (x == null && y == null) return 0;
        if (x == null) return 1;
        if (y == null) return -1;
        if (typeof x === 'string' && typeof y === 'string') {
            // Dates are ISO strings, so lexical order is chronological.
            return x.localeCompare(y) * factor;
        }
        return (x - y) * factor;
    });
}

// ─── Modals ──────────────────────────────────────
// Remembers what had focus so closing a dialog returns the caret where the
// user left it instead of dumping it on <body>.
const _focusReturn = {};

function openModal(id) {
    _focusReturn[id] = document.activeElement;
    const overlay = document.getElementById(id);
    overlay.classList.add('active');
    // Focus the first control so keyboard users start inside the dialog.
    const first = overlay.querySelector(
        'input:not([type=hidden]), textarea, select, button');
    if (first) first.focus();
}

function closeModal(id) {
    document.getElementById(id).classList.remove('active');
    const previous = _focusReturn[id];
    if (previous && document.contains(previous)) previous.focus();
    delete _focusReturn[id];
}

// Esc closes the topmost open dialog.
document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    const open = [...document.querySelectorAll('.modal-overlay.active')];
    if (!open.length) return;
    const topmost = open.reduce((a, b) =>
        (+getComputedStyle(b).zIndex || 0) >= (+getComputedStyle(a).zIndex || 0) ? b : a);
    closeModal(topmost.id);
});

// Keeps a role="switch" button's visual state and aria-checked in sync.
function toggleSwitch(el) {
    const on = el.classList.toggle('on');
    el.setAttribute('aria-checked', on ? 'true' : 'false');
    return on;
}
