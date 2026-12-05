// Activity: what each connector is doing and how healthy it is, the runs
// (each opens onto the listings it brought in and its own log), what the AI
// cost, and for the admin (whose log names everyone's hunts) the global log
// beside it -- read to understand what just happened, so it sits next to the
// tables rather than on a screen of its own.

let actions = { actions: [], last_24h: [], ai_7d: [] };
let logLevel = '';
let logSource = null;
let logEntries = [];          // the global log, oldest first, kept while you are elsewhere
const LOG_KEEP = 600;
const openRuns = new Set();   // run ids expanded in the table
const runDetail = {};         // run id -> /actions/<id>

const CONNECTOR_STATE = { fetching: 'warn', waiting: 'good', capped: 'warn', breaker: 'bad', paused: '', off: '' };

function renderActivity() {
    const admin = true;   // everyone signed in has full access
    document.getElementById('main').innerHTML = '<div class="activity"><div class="page" id="activity-main"></div>'
        + (admin ? '<aside class="logcol"><div class="logcol-head"><span class="eyebrow">Log</span><span class="right"></span>'
            + [['', 'all'], ['WARNING', 'warn'], ['ERROR', 'error']].map(([v, l]) => '<button class="chip'
                + (v === logLevel ? ' on' : '') + '" onclick="setLogLevel(this, \'' + v + '\')">' + l + '</button>').join('')
            + '</div><div class="loglist" id="loglist"></div></aside>' : '') + '</div>';
    if (admin) startLogStream();
    loadActions();
}

async function loadActions() {
    loadActions.at = Date.now();
    const data = await api('/actions?limit=40');
    if (!data.error) actions = data;
    // Open runs follow their listings through the pipeline.
    await Promise.all([...openRuns].map(loadRun));
    renderActivityLive();
}

// Every poll: the connector table is a gauge. The action log is a table to
// read, so it reloads on its own slower cadence.
function renderActivityLive() {
    const el = document.getElementById('activity-main');
    if (!el) return;
    if (Date.now() - (loadActions.at || 0) > 15000) return loadActions();
    const s = engineStatus;
    el.innerHTML = '<h1 class="screen-title">Activity</h1>'
        + (s ? engineHead(s) + connectorTable(s) : '<div class="empty">Could not reach the scheduler.</div>')
        + spendTable() + actionsTable();
}

function engineHead(s) {
    const admin = true;   // everyone signed in has full access
    return '<div class="card"><div class="row"><i class="dot ' + (s.paused ? 'bad' : 'on') + '"></i>'
        + '<b>' + (s.paused ? 'Paused' : 'Running') + '</b>'
        + (s.queued_evaluations ? '<span class="muted"><span class="spinner"></span> ' + s.queued_evaluations
            + ' waiting to be judged</span>' : '')
        + (admin ? '<span class="right"></span><button class="btn sm" onclick="togglePaused()">'
            + (s.paused ? 'Resume' : 'Pause') + '</button><button class="btn sm primary" onclick="runNow()">Run now</button>' : '')
        + '</div></div>';
}

function connectorTable(s) {
    const day = Object.fromEntries((actions.last_24h || []).map(d => [d.connector, d]));
    const admin = true;   // everyone signed in has full access
    return '<div class="card flush"><table><thead><tr><th>Source</th><th>State</th><th>Now</th><th class="num">Gap</th>'
        + '<th class="num">Next</th><th class="num">Last hour</th><th class="num">24 h found</th><th class="num">24 h new</th>'
        + '<th class="num">Errors</th>' + (admin ? '<th></th>' : '') + '</tr></thead><tbody>'
        + s.connectors.map(c => {
            const d = day[c.name] || {}, name = esc(c.name);
            const doing = c.busy ? c.busy.query + (c.busy.hunt ? ' · ' + c.busy.hunt : '')
                : c.last ? relativeTime(c.last.at) + ' · ' + c.last.query : '';
            return '<tr title="' + esc(c.shares.map(h => h.hunt + ': ' + h.actions).join(', ')) + '">'
                + '<td class="m-' + name + '">' + name + '</td><td><span class="pill ' + (CONNECTOR_STATE[c.state] || '')
                + '">' + esc(c.state) + '</span></td><td class="muted">' + esc(doing) + '</td>'
                + '<td class="num">' + clock(Math.round(c.gap)) + '</td>'
                + '<td class="num">' + (c.state === 'waiting' ? clock(c.next_in_seconds) : '—') + '</td>'
                + '<td class="num">' + c.actions_last_hour + ' / ' + c.cap + '</td><td class="num">' + (d.found || 0) + '</td>'
                + '<td class="num">' + (d.new || 0) + '</td><td class="num' + (d.errors ? ' bad' : '') + '">' + (d.errors || 0) + '</td>'
                + (admin ? '<td class="num nowrap"><button class="btn sm" onclick="runNow(\'' + name + '\')">Run</button> '
                    + '<button class="btn sm" onclick="toggleConnector(\'' + name + '\', ' + (c.state !== 'off') + ')">'
                    + (c.state === 'off' ? 'Turn on' : 'Turn off') + '</button></td>' : '') + '</tr>';
        }).join('') + '</tbody></table></div>';
}

function spendTable() {
    const rows = actions.ai_7d || [];
    if (!rows.length) return '';
    const cost = rows.reduce((n, r) => n + (r.cost_usd || 0), 0), known = rows.some(r => r.cost_usd != null);
    return '<div class="card flush"><table><thead><tr><th>AI, 7 days</th><th>Model</th><th class="num">Judgements</th>'
        + '<th class="num">Cost</th></tr></thead><tbody>' + rows.map(r => '<tr><td>' + esc(r.day) + '</td><td>'
            + esc(r.model) + '</td><td class="num">' + r.calls + '</td><td class="num">'
            + (r.cost_usd != null ? '$' + r.cost_usd.toFixed(2) : '—') + '</td></tr>').join('')
        + '<tr><td colspan="2"><b>Total</b></td><td class="num"><b>' + rows.reduce((n, r) => n + r.calls, 0) + '</b></td>'
        + '<td class="num"><b>' + (known ? '$' + cost.toFixed(2) : 'not reported') + '</b></td></tr></tbody></table></div>';
}

function actionsTable() {
    const rows = actions.actions || [];
    if (!rows.length) return '<div class="empty">No runs yet.</div>';
    return '<div class="card flush"><table class="runs"><thead><tr><th>When</th><th>Source</th><th>Hunt</th><th>Query</th>'
        + '<th class="num">Took</th><th class="num">Found</th><th class="num">New</th></tr></thead><tbody>'
        + rows.map(a => '<tr class="run-row' + (openRuns.has(a.id) ? ' open' : '') + '" onclick="toggleRun(' + a.id + ')">'
            + '<td><span class="caret"></span>' + esc(relativeTime(a.at)) + '</td><td class="m-' + esc(a.connector) + '">'
            + esc(a.connector) + '</td><td>' + esc(a.hunt || '') + '</td><td>' + esc(a.query || a.action) + '</td>'
            + '<td class="num">' + (a.duration_ms / 1000).toFixed(1) + 's</td>'
            + (a.result === 'error' ? '<td class="num" colspan="2"><span class="pill bad">' + esc(a.error_class) + '</span></td>'
               : '<td class="num">' + a.found + '</td><td class="num' + (a.new ? ' good' : '') + '">' + a.new + '</td>')
            + '</tr>' + (openRuns.has(a.id) ? '<tr class="run-detail"><td colspan="7">' + runHtml(a) + '</td></tr>' : ''))
            .join('') + '</tbody></table></div>';
}

// ─── One run ───────────────────────────────────────────────

async function loadRun(id) {
    const data = await api('/actions/' + id);
    runDetail[id] = data.error ? { error: data.error } : data;
}

async function toggleRun(id) {
    if (openRuns.has(id)) {
        openRuns.delete(id);
    } else {
        openRuns.add(id);
        renderActivityLive();          // open at once, filled when the details arrive
        await loadRun(id);
    }
    renderActivityLive();
}

const RUN_STATE = { passed: 'good', failed: 'bad', rejected: '', new: 'warn' };

function runHtml(a) {
    const d = runDetail[a.id];
    if (!d) return '<div class="muted"><span class="spinner"></span> Loading…</div>';
    if (d.error) return '<div class="muted">' + esc(d.error) + '</div>';
    const listings = d.listings.length ? '<div class="run-listings">' + d.listings.map(l =>
        '<div class="run-listing"><span class="pill ' + (RUN_STATE[l.state] || '') + '">'
        + esc(l.state === 'new' ? 'judging' : l.state) + '</span>'
        + '<a href="' + esc(safeUrl(l.url)) + '" target="_blank" rel="noopener" onclick="event.stopPropagation()">'
        + esc(l.title) + '</a><span class="muted">' + (l.price ? esc(l.price + ' ' + l.currency) + ' · ' : '')
        + esc(l.hunt) + (l.rank != null ? ' · rank ' + num(l.rank, 0) : '')
        + (l.reject_reason ? ' · ' + esc(l.reject_reason) : '') + '</span></div>').join('') + '</div>'
        : '<div class="muted">' + (a.new ? 'Its listings were not recorded (older runs) or are in none of your hunts now.' : 'Nothing new in this run.') + '</div>';
    const log = d.log == null ? '' : '<div class="run-log">' + (d.log.length ? d.log.map(logLineHtml).join('')
        : '<div class="muted">No log lines (the log may have rotated since).</div>') + '</div>';
    return listings + log;
}

async function togglePaused() {
    await api('/scheduler/paused', 'PUT', { paused: !(engineStatus && engineStatus.paused) });
    poll();
}

async function toggleConnector(name, paused) {
    await api('/scheduler/connectors/' + encodeURIComponent(name) + '/paused', 'PUT', { paused });
    poll();
}

async function runNow(connector) {
    await api('/scheduler/trigger' + (connector ? '?connector=' + encodeURIComponent(connector) : ''), 'POST');
    setTimeout(poll, 700);
}

// ─── Global log ────────────────────────────────────────────
// History first (the file's tail), then the stream. The buffer survives
// leaving the screen, and the level filter only changes what is shown.

const LOG_LEVELS = { '': null, WARNING: ['WARNING', 'ERROR'], ERROR: ['ERROR'] };

function setLogLevel(button, level) {
    logLevel = level;
    document.querySelectorAll('.logcol-head .chip').forEach(c => c.classList.toggle('on', c === button));
    paintLog();
}

function stopLogStream() {
    if (logSource) logSource.close();
    logSource = null;
}

async function startLogStream() {
    stopLogStream();
    paintLog();
    const data = await api('/logs?per_page=300');
    if (!document.getElementById('loglist')) return;
    if (Array.isArray(data.entries)) logEntries = data.entries.slice().reverse();
    paintLog();
    logSource = new EventSource('/api/logs/stream');
    logSource.onmessage = e => {
        try { addLog(JSON.parse(e.data)); } catch (err) { /* a partial line */ }
    };
}

function shownLog(entry) {
    const levels = LOG_LEVELS[logLevel];
    return !levels || levels.includes(entry.level);
}

function paintLog() {
    const el = document.getElementById('loglist');
    if (!el) return;
    el.innerHTML = logEntries.filter(shownLog).map(logLineHtml).join('');
    el.scrollTop = el.scrollHeight;
}

function addLog(entry) {
    logEntries.push(entry);
    if (logEntries.length > LOG_KEEP) logEntries.splice(0, logEntries.length - LOG_KEEP);
    const el = document.getElementById('loglist');
    if (!el || !shownLog(entry)) return;
    // Follow the tail only when you are at it: scrolled up, you are reading.
    const atEnd = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
    el.insertAdjacentHTML('beforeend', logLineHtml(entry));
    while (el.childElementCount > LOG_KEEP) el.removeChild(el.firstChild);
    if (atEnd) el.scrollTop = el.scrollHeight;
}

// One colour per subsystem, as the console formatter does, so a scrolling
// log is scannable without reading it.
const LOG_SUBSYSTEM = ['connectors', 'ai', 'pipeline', 'scheduler', 'notifications', 'db', 'web'];

function logLineHtml(entry) {
    const logger = (entry.logger || '').replace(/^dealcourier\./, '');
    const part = logger.split('.')[0];
    // MainThread says nothing; other thread names tell concurrent work apart.
    const thread = entry.thread && entry.thread !== 'MainThread' ? entry.thread : '';
    return '<div class="logline"><span class="tags"><time>' + esc((entry.timestamp || '').slice(11, 19)) + '</time>'
        + '<span class="lvl ' + esc(entry.level || '') + '">' + esc((entry.level || '').slice(0, 4)) + '</span>'
        + (thread ? '<span class="thr">[' + esc(thread) + ']</span>' : '')
        + '<span class="lgr' + (LOG_SUBSYSTEM.includes(part) ? ' l-' + part : '') + '">' + esc(logger) + '</span></span>'
        + '<span class="msg">' + esc(entry.message || '') + '</span></div>';
}
