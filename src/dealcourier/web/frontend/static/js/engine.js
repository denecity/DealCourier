// Engine: what the scraper is doing now, what it did, and the log beside it.
//
// Schedule and Logs are merged on purpose. The log is only ever read to
// understand what the engine just did, so putting it anywhere else means
// switching screens mid-thought.

let runsCache = { runs: [], summary: {} };
let logLevel = '';

async function renderEngine() {
    const el = document.getElementById('engine-main');
    const s = engineStatus;
    if (!s) {
        el.innerHTML = '<div class="empty">Could not reach the scheduler.</div>';
        return;
    }

    el.innerHTML = runningCard(s) + statCards() + runsTable();
}

function runningCard(s) {
    const run = s.active_run;
    const presets = [15, 30, 60, 120, 240];
    const chips = presets.map(m =>
        '<button class="chip' + (m === s.interval_minutes ? ' on' : '') + '"'
        + ' onclick="setInterval_(' + m + ')">'
        + (m >= 60 ? m / 60 + 'h' : m + 'm') + '</button>').join('');

    const foot = '<div class="row" style="margin-top:14px;padding-top:12px;'
        + 'border-top:1px solid var(--line-2)">' + chips
        + '<span style="margin-left:auto" class="muted">'
        + (s.paused ? 'Paused'
            : s.next_run_in_seconds != null
                ? 'Next run in ' + clock(s.next_run_in_seconds) : 'Not scheduled')
        + '</span>'
        + '<button class="btn sm" onclick="togglePaused()">'
        + (s.paused ? 'Resume' : 'Pause') + '</button>'
        + '<button class="btn sm primary" onclick="runNow()">Run now</button>'
        + '</div>';

    if (!run) {
        return '<div class="card">'
            + '<div class="row"><span class="eyebrow">Idle</span>'
            + (s.queued_evaluations
                ? '<span class="muted"><span class="spinner"></span> Evaluating '
                  + s.queued_evaluations + ' queued</span>' : '')
            + '</div>' + foot + '</div>';
    }

    const pct = Math.round((run.fraction || 0) * 100);
    return '<div class="card">'
        + '<div class="row">'
        + '<i class="dot warn"></i>'
        + '<b>Running · ' + esc((run.hunts || []).join(', ')) + '</b>'
        + '<span class="muted">' + clock(run.elapsed_seconds) + ' · ' + run.found
        + ' found · ' + run.new + ' new'
        + (s.queued_evaluations ? ' · ' + s.queued_evaluations + ' queued' : '') + '</span>'
        + '<span style="margin-left:auto;font-size:20px;font-weight:700;color:var(--peach)">'
        + pct + '%</span></div>'
        + '<div class="track" style="height:5px;margin:10px 0"><i style="width:' + pct + '%"></i></div>'
        + (run.platforms || []).map(p =>
            '<div class="mrow"><span class="mname m-' + esc(p.platform) + '">'
            + esc(p.platform) + '</span>'
            + '<span class="track"><i style="width:'
            + Math.round(p.terms_total ? p.terms_done / p.terms_total * 100 : 0) + '%"></i></span>'
            + '<span class="mcount">' + p.terms_done + ' / ' + p.terms_total + '</span></div>').join('')
        + foot + '</div>';
}

function statCards() {
    const s = runsCache.summary;
    if (!s.runs) return '';
    const slow = s.median_seconds && s.median_seconds > 1500;
    return '<div class="statgrid" style="margin-top:14px">'
        + card('Success rate', pct(s.success_rate), 'm-tutti',
               s.completed + ' of the last ' + s.runs)
        + card('Median duration', s.median_seconds != null ? clock(s.median_seconds) : '—',
               slow ? 'm-anibis' : '')
        + card('New listings', s.new_listings, '', 'across those runs')
        + card('Passed', s.passed, 'm-tutti', s.notified + ' notified')
        + '</div>';
}

function card(label, value, cls, hint) {
    return '<div class="card statcard"><div class="eyebrow">' + esc(label) + '</div>'
        + '<div class="v ' + (cls || '') + '">' + esc(String(value)) + '</div>'
        + (hint ? '<div class="hint">' + esc(hint) + '</div>' : '') + '</div>';
}

function runsTable() {
    const runs = runsCache.runs || [];
    if (!runs.length) return '<div class="empty">No runs yet.</div>';
    return '<div class="card" style="margin-top:14px;padding:0">'
        + '<table><thead><tr><th>When</th><th>Hunt</th><th>Status</th>'
        + '<th class="num">Took</th><th class="num">Found</th><th class="num">New</th>'
        + '<th class="num">Passed</th></tr></thead><tbody>'
        + runs.map(r => {
            const seconds = r.finished_at
                ? Math.round(hoursBetween(r.started_at, r.finished_at) * 3600) : null;
            const slow = seconds && seconds > 1500;
            const pillCls = r.status === 'completed' ? 'good'
                : r.status === 'failed' ? 'bad' : 'warn';
            const label = r.status === 'completed' ? 'ok'
                : r.status === 'running' ? 'live' : r.status;
            return '<tr><td>' + esc(relativeTime(r.started_at)) + '</td>'
                + '<td>' + esc(r.search_item) + '</td>'
                + '<td><span class="pill ' + pillCls + '">' + esc(label) + '</span></td>'
                + '<td class="num' + (slow ? ' m-anibis' : '') + '">'
                + (seconds != null ? clock(seconds) : '—') + '</td>'
                + '<td class="num">' + r.listings_found + '</td>'
                + '<td class="num">' + r.listings_new + '</td>'
                + '<td class="num" style="font-weight:600'
                + (r.listings_passed ? ';color:var(--mint)' : '') + '">'
                + r.listings_passed + '</td></tr>';
        }).join('')
        + '</tbody></table></div>';
}

function clock(seconds) {
    if (seconds < 60) return seconds + 's';
    const m = Math.floor(seconds / 60);
    if (m < 60) return m + 'm ' + String(seconds % 60).padStart(2, '0') + 's';
    return Math.floor(m / 60) + 'h ' + String(m % 60).padStart(2, '0') + 'm';
}

async function loadRuns() {
    runsCache = await (await fetch(API + '/api/scrape-runs?per_page=25')).json();
    if (currentScreen === 'engine') renderEngine();
}

async function setInterval_(minutes) {
    await fetch(API + '/api/scheduler/interval', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ minutes }),
    });
    pollEngine();
}

async function togglePaused() {
    await fetch(API + '/api/scheduler/paused', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paused: !(engineStatus && engineStatus.paused) }),
    });
    pollEngine();
}

async function runNow() {
    await fetch(API + '/api/scheduler/trigger', { method: 'POST' });
    setTimeout(pollEngine, 700);
}

// ─── Live log ──────────────────────────────────────────────

function setLogLevel(button, level) {
    logLevel = level;
    document.querySelectorAll('.logcol-head .chip').forEach(c => c.classList.remove('on'));
    button.classList.add('on');
    startLogStream();
}

function startLogStream() {
    if (logEventSource) logEventSource.close();
    document.getElementById('loglist').innerHTML = '';
    logEventSource = new EventSource(
        API + '/api/logs/stream' + (logLevel ? '?level=' + logLevel : ''));
    logEventSource.onmessage = e => {
        try { appendLog(JSON.parse(e.data)); } catch (err) {}
    };
}

// Each subsystem gets its own colour so a scrolling log is scannable without
// reading it -- the same scheme the console formatter uses.
const LOG_SUBSYSTEM = {
    scrapers: 'l-scrapers', ai: 'l-ai', scheduler: 'l-scheduler',
    notifications: 'l-notifications', db: 'l-db', web: 'l-web',
};

function shortLogger(name) {
    // "dealcourier.scrapers.ricardo" -> "scrapers.ricardo"
    return (name || '').replace(/^dealcourier\./, '');
}

function appendLog(entry) {
    const el = document.getElementById('loglist');
    if (!el) return;
    // Bounded: an all-night scrape would otherwise grow this node without end.
    if (el.childElementCount > 400) el.removeChild(el.firstChild);

    const logger = shortLogger(entry.logger);
    const subsystem = LOG_SUBSYSTEM[logger.split('.')[0]] || '';
    // MainThread carries no information; every other thread name does, and it
    // is the only way to tell concurrent evaluations apart.
    const thread = entry.thread && entry.thread !== 'MainThread' ? entry.thread : '';

    const row = document.createElement('div');
    row.className = 'logline';
    // Tags in their own box so they form one column of their own; the message
    // then starts on the same edge on every line instead of wherever the tags
    // happened to end.
    row.innerHTML = '<span class="tags">'
        + '<time>' + esc((entry.timestamp || '').slice(11, 19)) + '</time>'
        + '<span class="lvl ' + esc(entry.level || '') + '">'
        + esc((entry.level || '').slice(0, 4)) + '</span>'
        + (thread ? '<span class="thr">[' + esc(thread) + ']</span>' : '')
        + '<span class="lgr ' + subsystem + '">' + esc(logger) + '</span>'
        + '</span>'
        + '<span class="msg">' + esc(entry.message || '') + '</span>';
    el.appendChild(row);
    el.scrollTop = el.scrollHeight;
}
