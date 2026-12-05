// Start screen: your hunts as a stack of rows, the ones with something new
// first. Each says what is new since you last looked and the best of it, its
// last two weeks, today's passes, and whether the hunt is healthy.

// Hunts the model is drafting right now ("Describe a hunt"). Drafting takes
// a minute or two, so a draft gets a row from the moment it starts; the
// server finishes it even if this page is closed.
let draftJobs = [];

function renderStart() {
    const live = huntsCache.filter(h => h.enabled);
    const unseen = huntsCache.reduce((n, h) => n + h.unseen, 0);
    const today = huntsCache.reduce((n, h) => n + h.passes_today, 0);
    const attention = live.filter(h => h.health.severity === 'bad' || h.health.severity === 'warn').length;
    // Paused hunts sink; otherwise your order.
    const order = [...huntsCache].sort((a, b) => (b.enabled - a.enabled));
    document.getElementById('main').innerHTML = '<div class="page start">'
        + '<div class="page-head"><h1 class="screen-title">Hunts</h1><div class="right">'
        + '<button class="btn ai" onclick="describeHunt()">Describe a hunt</button>'
        + '<button class="btn primary" onclick="newHuntDialog()">New hunt</button></div></div>'
        + (huntsCache.length ? '<div class="summary">'
            + summaryStat(unseen, 'new to look at', unseen ? 'good' : '')
            + summaryStat(today, 'passed in 24 hours')
            + summaryStat(live.length + (live.length < huntsCache.length ? '<small> / ' + huntsCache.length + '</small>' : ''),
                          'hunts running')
            + summaryStat(attention, attention === 1 ? 'needs a look' : 'need a look', attention ? 'warn' : '')
            + '</div>' : '')
        + '<div class="hlist">' + draftJobs.map(draftRow).join('') + order.map(huntRow).join('') + '</div>'
        + (huntsCache.length || draftJobs.length ? ''
            : '<div class="empty"><p>No hunts yet.</p><p class="hint">Describe what you are looking for and the model '
              + 'drafts the whole hunt, or set one up yourself.</p></div>')
        + '</div>';
    bindTips(document.getElementById('main'));
}

function summaryStat(value, label, tone) {
    return '<div class="sum"><b class="' + (tone || '') + '">' + value + '</b><span>' + esc(label) + '</span></div>';
}

function huntRow(h) {
    const b = h.best, base = '#/hunt/' + h.id + '/';
    const days = (h.trend || []).map((_, i, all) => {
        const d = new Date(Date.now() - (all.length - 1 - i) * 86400000);
        return d.toLocaleDateString(LOCALE, { weekday: 'short', day: 'numeric', month: 'short' });
    });
    return '<article class="hrow link sev-' + h.health.severity + (h.enabled ? '' : ' off') + '"'
        + ' onclick="openHuntRow(event, ' + h.id + ')">'
        + '<div class="hrow-main"><div class="row tight"><i class="dot ' + DOT[h.health.severity] + '"></i>'
        + '<a class="hrow-name" href="' + base + 'inbox">' + esc(h.name) + '</a>'
        + (h.enabled ? '' : '<span class="pill">paused</span>') + '</div>'
        + '<div class="diag ' + h.health.severity + '">' + esc(h.health.text) + '</div>'
        + '<div class="hrow-src">' + (h.sources || []).map(s => '<span class="src"><i style="background:'
            + platformColor(s) + '"></i>' + esc(s) + '</span>').join('') + '</div></div>'
        + '<div class="hrow-nums">'
        + '<div><b class="' + (h.unseen ? 'good' : 'muted') + '">' + h.unseen + '</b><span>new</span></div>'
        + '<div><b>' + h.passes_today + '</b><span>today</span></div>'
        + '<div><b>' + num(h.week.passed / 7, 1) + '</b><span>a day</span></div></div>'
        + '<div class="hrow-trend">' + (h.trend ? miniColumns(h.trend, days) : '')
        + '<span class="hint">14 days</span></div>'
        + (b ? '<a class="hrow-best" href="' + base + 'inbox/' + b.id + '">' + thumbHtml(b.image)
              + '<div class="d-body"><div class="eyebrow">Best new find</div><div class="d-title">' + esc(b.title)
              + '</div><div class="muted">' + esc(money(b.price, b.currency, b.price_period))
              + (b.rank != null ? ' · rank ' + num(b.rank, 0) : '') + '</div></div></a>'
            : '<div class="hrow-best none muted">Nothing new since you last looked.</div>')
        + '<div class="hrow-foot"><span class="muted">' + (h.last_run ? 'searched ' + relativeTime(h.last_run)
            : 'not searched yet') + '</span><nav class="hrow-links">'
        + '<a href="' + base + 'inbox">Inbox</a><a href="' + base + 'map">Map</a>'
        + '<a href="' + base + 'analytics">Analytics</a><a href="' + base + 'settings">Settings</a></nav></div>'
        + '</article>';
}

// A click anywhere on a row opens the hunt, unless it landed on a link or
// button of its own (the best find, a tab) or ended a text selection.
function openHuntRow(event, id) {
    if (event.target.closest('a, button') || String(getSelection())) return;
    location.hash = '#/hunt/' + id + '/inbox';
}

function draftRow(j) {
    const failed = j.status === 'error';
    return '<article class="hrow draft"><div class="hrow-main"><div class="row tight">'
        + (failed ? '<i class="dot bad"></i>' : '<span class="spinner"></span>')
        + '<b class="hrow-name">' + esc(j.request) + '</b></div>'
        + '<div class="diag ' + (failed ? 'bad' : 'idle') + '">'
        + (failed ? esc(j.error) : 'Drafting the hunt: where and how to search, its metrics and notes. '
                                   + 'This takes a couple of minutes.') + '</div></div>'
        + '<div class="hrow-foot">' + (failed ? '<button class="btn sm" onclick="retryDraft(\'' + j.id + '\')">Retry</button>'
                    + '<button class="btn sm" onclick="dismissDraft(\'' + j.id + '\')">Dismiss</button>'
                  : '<span class="muted">' + clock(j.elapsed_seconds || 0) + '</span>')
        + '</div></article>';
}

async function describeHunt() {
    const text = prompt('Describe what you are hunting for: a flat, a second-hand item, a job…');
    if (text && text.trim()) await startDraft(text.trim());
}

async function startDraft(request) {
    const job = await api('/search-items/generate', 'POST', { prompt: request });
    if (job.error) return alert(job.error);
    draftJobs = draftJobs.concat([job]);
    paintDrafts();
    later('drafts', 2000, pollDrafts);
}

function paintDrafts() {
    if (route.screen === 'start') renderStart();
    renderRail();
}

async function pollDrafts() {
    const data = await api('/search-items/generate');
    if (data.error) return later('drafts', 6000, pollDrafts);   // restarting; keep watching
    const jobs = data.jobs || [];
    // A finished draft is a new hunt: load it before its draft card goes, or
    // the card vanishes a beat before the hunt it became appears.
    const done = jobs.filter(j => j.status === 'done');
    if (done.length) {
        await Promise.all(done.map(j => api('/search-items/generate/' + j.id, 'DELETE')));
        await refreshHunts();
    }
    draftJobs = jobs.filter(j => j.status !== 'done');
    paintDrafts();
    if (draftJobs.some(j => j.status === 'running')) later('drafts', 3000, pollDrafts);
}

async function retryDraft(id) {
    const job = draftJobs.find(j => j.id === id);
    if (!job) return;
    await dismissDraft(id);
    await startDraft(job.request);
}

async function dismissDraft(id) {
    draftJobs = draftJobs.filter(j => j.id !== id);
    paintDrafts();
    await api('/search-items/generate/' + id, 'DELETE');
}
