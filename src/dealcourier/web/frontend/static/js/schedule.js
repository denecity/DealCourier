// Schedule tab: what the scheduler is doing, and what it has done.
//
// Scoped to scheduling only. Notifications, marketplace toggles and the rest of
// the config moved to the Settings tab, and the two bulk actions that used to
// live here went with them -- they were maintenance, not schedule, and "Clear
// All Listings" one click from "Run Scrape" was an accident waiting to happen.

let schedulePoll = null;
let scheduleStatus = null;
let scrapeRuns = [];
let runSummary = {};
// Newest first by default -- the run you care about is almost always the last one.
let runSort = { key: 'started_at', dir: 'desc' };
let expandedRuns = new Set();
let runsAreStale = false;

// ─── POLLING ──────────────────────────────────────
// Only while the tab is visible. A 30-minute ricardo scrape is otherwise
// completely silent, but polling a background tab forever is pure waste.

function startSchedulePolling() {
    stopSchedulePolling();
    loadSchedulerStatus();
    loadScrapeRuns();
    schedulePoll = setInterval(loadSchedulerStatus, 3000);
}

function stopSchedulePolling() {
    if (schedulePoll) clearInterval(schedulePoll);
    schedulePoll = null;
}

async function loadSchedulerStatus() {
    try {
        scheduleStatus = await (await fetch(API + '/api/scheduler/status')).json();
    } catch (e) {
        scheduleStatus = null;
    }
    renderSchedulerStatus();

    // Refetch the run list once, when a run we were watching finishes. Seeing
    // the progress bar complete and then a stale table would be worse than not
    // showing progress at all.
    if (scheduleStatus && scheduleStatus.active_run) {
        runsAreStale = true;
    } else if (runsAreStale) {
        runsAreStale = false;
        loadScrapeRuns();
    }
}

// ─── STATUS ──────────────────────────────────────

function renderSchedulerStatus() {
    const el = document.getElementById('scheduler-status');
    if (!el) return;
    const s = scheduleStatus;

    if (!s) {
        el.innerHTML = '<div class="sched-state">'
            + '<span class="badge badge-red">Unreachable</span>'
            + '<span class="muted">Could not read scheduler status.</span></div>';
        return;
    }

    const pill = !s.running ? '<span class="badge badge-red">Stopped</span>'
        : s.paused ? '<span class="badge badge-yellow">Paused</span>'
        : '<span class="badge badge-green">Active</span>';

    const next = s.paused ? 'No runs scheduled while paused'
        : s.next_run_in_seconds == null ? 'Not scheduled'
        : 'Next run in <strong>' + countdown(s.next_run_in_seconds) + '</strong>';

    const presets = [15, 30, 60, 120, 240];
    const custom = !presets.includes(s.interval_minutes);
    const chips = presets.map(m =>
        '<button class="chip' + (m === s.interval_minutes ? ' chip-on' : '') + '"'
        + ' onclick="setScrapeInterval(' + m + ')">' + formatInterval(m) + '</button>'
    ).join('');

    el.innerHTML = '<div class="sched-state">' + pill
        + '<span class="sched-next">' + next + '</span></div>'
        + '<div class="sched-row"><span class="sched-label">Run every</span>' + chips
        + '<input type="number" min="1" id="interval-input" class="chip-input"'
        + ' aria-label="Custom interval in minutes" placeholder="custom"'
        + ' value="' + (custom ? s.interval_minutes : '') + '"'
        + ' onkeydown="if(event.key===\'Enter\')setIntervalFromInput()">'
        + '<button class="chip' + (custom ? ' chip-on' : '') + '"'
        + ' onclick="setIntervalFromInput()">min</button></div>'
        + '<div class="sched-row">'
        + '<button class="btn btn-primary btn-sm" onclick="triggerScrape()">Run now</button>'
        + '<button class="btn btn-sm" onclick="togglePaused()">'
        + (s.paused ? 'Resume schedule' : 'Pause schedule') + '</button>'
        + '<span id="sched-message" role="status" aria-live="polite" class="muted"></span>'
        + '</div>'
        + renderProgress(s);
}

function formatInterval(minutes) {
    return minutes >= 60 && minutes % 60 === 0 ? (minutes / 60) + 'h' : minutes + 'm';
}

function countdown(seconds) {
    if (seconds < 60) return seconds + 's';
    const m = Math.floor(seconds / 60);
    if (m < 60) return m + 'm ' + String(seconds % 60).padStart(2, '0') + 's';
    return Math.floor(m / 60) + 'h ' + String(m % 60).padStart(2, '0') + 'm';
}

// ─── LIVE PROGRESS ──────────────────────────────────────
// Deliberately small. This answers "is it working right now"; the Logs tab is
// still where you go for detail.

function renderProgress(s) {
    const run = s.active_run;
    if (!run) {
        return s.queued_evaluations
            ? '<div class="progress-card idle"><span class="spinner"></span>'
              + '<span>Evaluating ' + s.queued_evaluations + ' queued listing(s)</span></div>'
            : '';
    }

    const pct = Math.round((run.fraction || 0) * 100);
    const bars = run.platforms.map(p => {
        const share = p.terms_total ? p.terms_done / p.terms_total : 0;
        return '<div class="pp-row"><span class="pp-name">' + esc(p.platform) + '</span>'
            + '<span class="pp-track"><span class="pp-fill' + (p.finished ? ' done' : '')
            + '" style="width:' + Math.round(share * 100) + '%"></span></span>'
            + '<span class="pp-count">' + p.terms_done + '/' + p.terms_total + '</span></div>';
    }).join('');

    return '<div class="progress-card">'
        + '<div class="pc-head"><span class="spinner"></span>'
        + '<strong>' + esc(run.search_item) + '</strong>'
        + '<span class="muted">' + run.found + ' found · ' + run.new + ' new · '
        + countdown(run.elapsed_seconds)
        + (s.queued_evaluations ? ' · ' + s.queued_evaluations + ' queued' : '')
        + '</span><span class="pc-pct">' + pct + '%</span></div>'
        + '<div class="pc-track"><div class="pc-fill" style="width:' + pct + '%"></div></div>'
        + bars + '</div>';
}

// ─── CONTROLS ──────────────────────────────────────

function schedMessage(text, isError) {
    const el = document.getElementById('sched-message');
    if (!el) return;
    el.textContent = text;
    el.className = isError ? 'msg-error' : 'muted';
    if (text) setTimeout(() => { if (el.textContent === text) el.textContent = ''; }, 5000);
}

async function setScrapeInterval(minutes) {
    const res = await fetch(API + '/api/scheduler/interval', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ minutes })
    });
    const data = await res.json();
    if (data.error) return schedMessage(data.error, true);
    // Report what took effect, not what was asked for. The old version showed
    // nothing at all, so a save that never landed was invisible.
    schedMessage('Now running every ' + formatInterval(data.minutes));
    loadSchedulerStatus();
}

function setIntervalFromInput() {
    const value = parseInt(document.getElementById('interval-input').value, 10);
    if (!value || value < 1) return schedMessage('Enter a whole number of minutes', true);
    setScrapeInterval(value);
}

async function togglePaused() {
    const paused = !(scheduleStatus && scheduleStatus.paused);
    const res = await fetch(API + '/api/scheduler/paused', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ paused })
    });
    const data = await res.json();
    if (data.error) return schedMessage(data.error, true);
    schedMessage(data.paused ? 'Schedule paused' : 'Schedule resumed');
    loadSchedulerStatus();
}

async function triggerScrape() {
    await fetch(API + '/api/scheduler/trigger', { method: 'POST' });
    schedMessage('Scrape triggered');
    setTimeout(loadSchedulerStatus, 800);
}

// ─── RUNS ──────────────────────────────────────

async function loadScrapeRuns() {
    const data = await (await fetch(API + '/api/scrape-runs?per_page=50')).json();
    scrapeRuns = (data.runs || []).map(r => ({
        ...r,
        // Duration isn't a stored column; derive it once so it can be sorted on.
        _duration: r.finished_at ? hoursBetween(r.started_at, r.finished_at) : null,
    }));
    runSummary = data.summary || {};
    renderScrapeRuns();
}

function renderScrapeRuns() {
    const container = document.getElementById('scrape-runs-container');
    if (!container) return;
    if (!scrapeRuns.length) {
        container.innerHTML = '<div class="empty-state"><h3>No scrape runs yet</h3>'
            + '<p>Hit <em>Run now</em>, or wait for the next scheduled run.</p></div>';
        return;
    }
    container.innerHTML = runSummaryStrip() + runTrend() + runTable();
}

function runSummaryStrip() {
    const s = runSummary;
    if (!s.runs) return '';
    const unhealthy = (s.failed || 0) + (s.interrupted || 0);
    return '<div class="stat-grid compact">'
        + statCard('Success rate', pct(s.success_rate),
                   s.completed + ' of the last ' + s.runs + ' runs')
        + statCard('Median duration',
                   s.median_seconds == null ? '—' : countdown(s.median_seconds))
        + statCard('New listings', s.new_listings, 'across those runs')
        + statCard('Passed', s.passed, s.notified + ' notified')
        + (unhealthy ? statCard('Needs a look', unhealthy, 'failed or interrupted') : '')
        + '</div>';
}

function runTrend() {
    // Oldest first so the chart reads left to right.
    const runs = [...scrapeRuns].reverse();
    if (runs.length < 2) return '';
    return '<div class="chart-box"><h4>Recent runs</h4>'
        + lineChart(runs.map(r => shortTime(r.started_at)), [
            { name: 'Found', colour: CHART_COLOURS[0], values: runs.map(r => r.listings_found) },
            { name: 'New', colour: CHART_COLOURS[1], values: runs.map(r => r.listings_new) },
            { name: 'Passed', colour: CHART_COLOURS[2], values: runs.map(r => r.listings_passed) },
        ], { title: 'listings per run' })
        + '</div>';
}

function statusBadge(status) {
    const cls = status === 'completed' ? 'badge-green'
        : status === 'failed' ? 'badge-red' : 'badge-yellow';
    return '<span class="badge ' + cls + '">' + esc(status) + '</span>';
}

function runTable() {
    const sorted = sortRows(scrapeRuns, runSort);
    const rows = sorted.map(r => {
        const started = parseUtc(r.started_at);
        // A cycle creeping from 4min to 40min is the main signal that Ricardo
        // rate-limiting is biting, so show it rather than making the reader
        // subtract two timestamps.
        const duration = r._duration != null ? formatDuration(r._duration)
            : (r.status === 'running' ? '…' : '—');
        const open = expandedRuns.has(r.id);
        const detail = open
            ? '<tr class="run-detail"><td colspan="9">' + runDetail(r) + '</td></tr>' : '';
        return '<tr class="run-row" onclick="toggleRun(' + r.id + ')" tabindex="0"'
            + ' onkeydown="if(event.key===\'Enter\'){event.preventDefault();toggleRun('
            + r.id + ')}">'
            + '<td class="chev">' + (open ? '▾' : '▸') + '</td>'
            + '<td title="' + esc(started ? started.toLocaleString() : '') + '">'
            + esc(relativeTime(r.started_at)) + '</td>'
            + '<td>' + esc(r.search_item) + '</td>'
            + '<td>' + statusBadge(r.status) + '</td>'
            + '<td>' + duration + '</td>'
            + '<td class="num">' + r.listings_found + '</td>'
            + '<td class="num">' + r.listings_new + '</td>'
            + '<td class="num">' + r.listings_passed + '</td>'
            + '<td class="num">' + r.notifications_sent + '</td></tr>' + detail;
    }).join('');

    const cols = [
        [null, ''], ['started_at', 'Time'], ['search_item', 'Search item'],
        ['status', 'Status'], ['_duration', 'Duration'],
        ['listings_found', 'Found'], ['listings_new', 'New'],
        ['listings_passed', 'Passed'], ['notifications_sent', 'Notified'],
    ];
    return '<div class="table-scroll"><table class="runs-table"><thead><tr>'
        + cols.map(([key, label]) => key
            ? sortableHeader(key, label, runSort, 'sortScrapeRuns')
            : '<th aria-hidden="true"></th>').join('')
        + '</tr></thead><tbody>' + rows + '</tbody></table></div>';
}

function runDetail(r) {
    const error = r.error_message
        ? '<p class="msg-error">' + esc(r.error_message) + '</p>' : '';

    if (!r.platforms || !r.platforms.length) {
        return error + '<p class="muted">No per-marketplace breakdown for this run — '
            + 'it predates that being recorded.</p>';
    }

    const rows = r.platforms.map(p =>
        '<tr><td>' + esc(p.platform) + '</td>'
        + '<td class="num">' + p.terms_queried + ' / ' + p.terms_available + '</td>'
        + '<td class="num">' + p.listings_found + '</td>'
        + '<td class="num">' + p.listings_new + '</td>'
        + '<td class="num">' + p.listings_relevant + '</td>'
        + '<td class="num">' + p.listings_passed + '</td>'
        + '<td class="num">' + (p.seconds == null ? '—' : countdown(Math.round(p.seconds)))
        + '</td><td class="msg-error">' + esc(p.error_message || '') + '</td></tr>').join('');

    return error + '<table class="term-table"><thead><tr><th>Marketplace</th>'
        + '<th class="num">Terms used</th><th class="num">Found</th><th class="num">New</th>'
        + '<th class="num">Relevant</th><th class="num">Passed</th>'
        + '<th class="num">Took</th><th></th></tr></thead><tbody>' + rows + '</tbody></table>';
}

function toggleRun(id) {
    if (expandedRuns.has(id)) expandedRuns.delete(id);
    else expandedRuns.add(id);
    renderScrapeRuns();
}

function sortScrapeRuns(key) {
    runSort = nextSort(runSort, key);
    renderScrapeRuns();
}
