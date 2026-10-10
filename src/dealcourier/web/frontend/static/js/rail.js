// Left rail: navigation, the hunt list, and the live scrape card.
//
// The scrape card is global rather than living on the Engine screen, because
// the thing it prevents is a 30-minute Ricardo run being completely invisible
// while you are looking at Deals.

let currentScreen = 'deals';
let huntsCache = [];
let engineStatus = null;

// Hunts the model is drafting right now. Shared state, declared here with the
// rest of it because the rail renders these before hunts.js has run -- a `let`
// in hunts.js is still in its temporal dead zone at that point, and even
// `typeof` on it throws.
let draftJobs = [];

function go(screen, arg) {
    currentScreen = screen;
    document.querySelectorAll('.screen').forEach(s => s.classList.remove('on'));
    document.getElementById('screen-' + screen).classList.add('on');
    document.querySelectorAll('#rail-nav .nav-item[data-screen]').forEach(b =>
        b.classList.toggle('on', b.dataset.screen === screen));

    // The queue keeps its selection when you come back, so only the screens
    // that show live or derived data reload on entry.
    if (screen === 'deals') loadDeals();
    else if (screen === 'homes') enterHomes();
    else if (screen === 'hunts') arg ? openHunt(arg) : renderHuntList();
    else if (screen === 'engine') renderEngine();
    else if (screen === 'settings') renderSettings();
}

// ─── Rail state ────────────────────────────────────────────

async function refreshRail() {
    try {
        huntsCache = await (await fetch(API + '/api/hunts')).json();
    } catch (e) {
        huntsCache = [];
    }
    renderRailHunts();
}

function renderRailHunts() {
    const el = document.getElementById('rail-hunts');
    document.getElementById('nav-hunts').textContent = huntsCache.length || '';

    el.innerHTML = huntsCache.map(h => {
        const severity = h.enabled ? (h.diagnosis.severity || 'idle') : 'idle';
        const dotClass = !h.enabled ? '' :
            severity === 'bad' ? 'bad' : severity === 'warn' ? 'warn' : 'on';
        return '<button class="nav-item' + (h.enabled ? '' : ' off') + '"'
            + ' onclick="go(\'hunts\', ' + h.id + ')" title="' + esc(h.name) + '">'
            + '<i class="dot ' + dotClass + '"></i>'
            + '<span class="name">' + esc(h.name) + '</span>'
            + (h.new ? '<span class="nav-count live">' + h.new + '</span>' : '')
            + '</button>';
    }).join('') + railDrafts();
}

// A hunt being drafted appears in the rail too, so leaving the Hunts screen
// while the model works does not hide the fact that it is still working.
function railDrafts() {
    return draftJobs.map(j =>
        '<button class="nav-item off" onclick="go(\'hunts\')"'
        + ' title="' + esc(j.request) + '">'
        + (j.status === 'error' ? '<i class="dot bad"></i>'
                                : '<span class="spinner"></span>')
        + '<span class="name">' + esc(j.request) + '</span></button>').join('');
}

function renderRailScrape() {
    const el = document.getElementById('rail-scrape');
    const run = engineStatus && engineStatus.active_run;
    const engineDot = document.getElementById('nav-engine');

    if (!run) {
        el.hidden = true;
        engineDot.textContent = '';
        return;
    }

    engineDot.innerHTML = '<i class="dot warn"></i>';
    const pct = Math.round((run.fraction || 0) * 100);
    // Whichever marketplace still has work is the one worth naming; a finished
    // one tells you nothing about what is happening now.
    const active = (run.platforms || []).find(p => !p.finished) || run.platforms[0];

    el.hidden = false;
    el.innerHTML = '<div class="eyebrow"><i class="dot warn"></i> Scraping'
        + '<span class="pcta">' + pct + '%</span></div>'
        + '<div class="who">' + esc(run.hunts ? run.hunts.join(', ') : '') + '</div>'
        + (active
            ? '<div class="where">' + esc(active.platform) + ' · '
              + active.terms_done + '/' + active.terms_total + '</div>'
            : '')
        + '<div class="track thin"><i style="width:' + pct + '%"></i></div>';
}

// ─── Poll ──────────────────────────────────────────────────
// One poll drives the rail card, the Engine screen and the Deals "new" count,
// so a scrape is visible from wherever you happen to be standing.

async function pollEngine() {
    try {
        engineStatus = await (await fetch(API + '/api/scheduler/status')).json();
    } catch (e) {
        engineStatus = null;
    }
    renderRailScrape();
    if (currentScreen === 'engine') renderEngine();

    // A finished run means new deals and changed hunt metrics.
    if (pollEngine.wasRunning && !(engineStatus && engineStatus.active_run)) {
        refreshRail();
        if (currentScreen === 'deals') loadDeals();
    }
    pollEngine.wasRunning = !!(engineStatus && engineStatus.active_run);
}
