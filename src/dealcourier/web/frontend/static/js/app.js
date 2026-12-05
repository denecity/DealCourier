// The shell: routes, the rail (bottom tabs on a phone), who is signed in, and
// the one poll that keeps the scrape indicator and the hunt cards live.
// Loaded last: it boots the app, so every other file must be defined.
//
// Routes: #/ (start), #/hunt/<id>/<tab>[/<listing>], #/activity, #/settings.
// The listing is what an alert links to: it opens, then drops off the address.

let me = null;
let huntsCache = [];     // /api/hunts: the start-screen cards
let itemsCache = [];     // /api/search-items: each hunt's settings
let engineStatus = null;
let route = parseRoute();   // before boot's first paint, which already asks it
const POLL_MS = 4000;

function parseRoute() {
    const [screen, id, tab, listing] = location.hash.replace(/^#\/?/, '').split('/');
    if (screen === 'hunt' && +id) return { screen, id: +id, tab: tab || 'inbox', listing: +listing || null };
    return { screen: ['activity', 'settings'].includes(screen) ? screen : 'start' };
}

function render() {
    route = parseRoute();
    renderRail();
    if (route.screen !== 'activity') stopLogStream();
    if (route.screen === 'hunt') return enterWorkspace(route);
    leaveWorkspace();
    if (route.screen === 'activity') renderActivity();
    else if (route.screen === 'settings') renderSettings();
    else renderStart();
}

window.addEventListener('hashchange', render);

async function refreshHunts() {
    const [cards, items] = await Promise.all([api('/hunts'), api('/search-items')]);
    huntsCache = Array.isArray(cards) ? cards : [];
    itemsCache = Array.isArray(items) ? items : [];
}

// ─── Rail ──────────────────────────────────────────────────

const DOT = { good: 'on', warn: 'warn', bad: 'bad', idle: '' };

function renderRail() {
    const on = screen => (route.screen === screen ? ' on' : '');
    const busy = ((engineStatus && engineStatus.connectors) || []).filter(c => c.busy);
    const unseen = huntsCache.reduce((n, h) => n + h.unseen, 0);
    document.getElementById('rail').innerHTML =
        '<div class="rail-head"><a class="wordmark" href="#/">DealCourier</a></div>'
        + '<div class="rail-nav">'
        + '<a class="nav-item' + on('start') + '" href="#/"><span class="label">Hunts</span>'
        + (unseen ? '<span class="nav-count live">' + unseen + '</span>' : '') + '</a>'
        + '<div class="nav-sub">' + huntsCache.map(h =>
            '<a class="nav-item' + (route.id === h.id ? ' on' : '') + (h.enabled ? '' : ' off') + '"'
            + ' href="#/hunt/' + h.id + '/inbox" title="' + esc(h.name) + '">'
            + '<i class="dot ' + DOT[h.health.severity] + '"></i><span class="name">' + esc(h.name) + '</span>'
            + (h.unseen ? '<span class="nav-count live">' + h.unseen + '</span>' : '') + '</a>').join('')
        + draftJobs.map(j => '<a class="nav-item off" href="#/"><span class="spinner"></span>'
            + '<span class="name">' + esc(j.request) + '</span></a>').join('') + '</div>'
        + '<a class="nav-item' + on('activity') + '" href="#/activity"><span class="label">Activity</span>'
        + (busy.length ? '<i class="dot warn"></i>' : '') + '</a>'
        + '<a class="nav-item' + on('settings') + '" href="#/settings"><span class="label">Settings</span></a>'
        + '</div>'
        // Global on purpose: a 30-minute Ricardo run must never be invisible.
        + (busy.length ? '<div class="rail-scrape"><div class="eyebrow"><i class="dot warn"></i> Searching</div>'
            + busy.map(c => '<div class="where">' + esc(c.name) + ' · ' + esc(c.busy.query) + '</div>').join('')
            + '</div>' : '');
}

// ─── Poll ──────────────────────────────────────────────────

async function poll() {
    const status = await api('/scheduler/status');
    engineStatus = status.error ? null : status;
    // A connector that just found something new means new listings and
    // changed hunt cards, wherever you are standing.
    const latest = ((engineStatus && engineStatus.connectors) || [])
        .map(c => c.last).filter(l => l && l.new).map(l => l.at).sort().pop() || '';
    if (poll.latest !== undefined && latest !== poll.latest) {
        await refreshHunts();
        if (route.screen === 'start') renderStart();
        else if (route.screen === 'hunt') refreshWorkspace();
    }
    poll.latest = latest;
    renderRail();
    if (route.screen === 'activity') renderActivityLive();
}

async function boot() {
    const theme = await api('/theme');
    if (theme.theme) setTheme(theme.theme, false);
    me = await api('/me');
    await refreshHunts();
    await pollDrafts();
    await poll();
    render();
    setInterval(poll, POLL_MS);
    syncAlerts();
}

document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    if (!document.getElementById('backdrop').hidden) closeModal();
    else if (route.screen === 'hunt') closeDetail();
});

boot();
