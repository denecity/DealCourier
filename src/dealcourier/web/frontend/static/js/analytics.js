// Analytics: how a hunt is going. Health checks, the headline numbers against
// the period before, activity over time, the funnel, a breakdown by platform,
// why listings stop, rank and price distributions, when listings appear, the
// searches and AI calls behind it, and which search terms pay off.
//
// /analytics sends the hunt's whole history as compact rows, once. The
// timeframe slider, the presets and the platform filter slice it here, so
// every chart and number below them agrees and follows the drag live.
//
// A new hunt's first search brings in everything already on offer: a day or
// two of hundreds of listings that would dwarf every later day and skew the
// per-hour and per-weekday counts. That start-up backfill is detected and left
// out unless you ask for it.

const AN_RANGES = [[7, '7d'], [14, '14d'], [30, '30d'], [90, '90d'], [0, 'All']];
const OUTCOMES = [
    { key: 'rejected', label: 'Rejected by rules', color: 'var(--dim)' },
    { key: 'failed', label: 'Judged, not passed', color: 'var(--peri)' },
    { key: 'pending', label: 'Waiting', color: 'var(--peach)' },
    { key: 'passed', label: 'Passed', color: 'var(--mint)' },
];
const DAY = 86400;
const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

// { id, data, all (every day key since the first match), backfill: { days, count },
//   skip, from, to (selected day keys), preset, platforms, mode, hidden }
let an = null;

async function renderAnalytics(body) {
    if (!an || an.id !== ws.id) {
        an = { id: ws.id, data: null, skip: remember('dc-an-skip') ?? true, preset: remember('dc-an-days') ?? 30,
               platforms: [], mode: 'outcome', hidden: [] };
    }
    body.innerHTML = '<div class="page"><span class="spinner"></span> Loading…</div>';
    const id = ws.id;
    const data = await api('/hunts/' + id + '/analytics');
    if (!ws || ws.id !== id || ws.tab !== 'analytics') return;
    if (data.error) {
        body.innerHTML = '<div class="empty">' + esc(data.error) + '</div>';
        return;
    }
    const f = data.fields;
    data.rows = data.rows.map(r => Object.fromEntries(f.map((k, i) => [k, r[i]])));
    for (const r of data.rows) r.day = dayKey(r.at);
    an.data = data;
    const first = data.rows.length ? data.rows[0].at : data.now - 29 * DAY;
    an.all = dayList(data.now, Math.round((data.now - first) / DAY) + 1).filter(k => k >= dayKey(first));
    an.backfill = findBackfill(data.rows, an.all);
    applyPreset(an.preset);
    body.innerHTML = '<div class="page an"><div id="an-top"></div><div id="an-content"></div></div>';
    paintAnalytics();
}

// The leading days whose matches tower over the hunt's ordinary day: more
// than four times the median day after them (and at least 20 over it).
// At most a week; none for a hunt younger than that.
function findBackfill(rows, all) {
    if (all.length < 7) return { days: 0, count: 0 };
    const per = {};
    for (const r of rows) per[r.day] = (per[r.day] || 0) + 1;
    const counts = all.map(k => per[k] || 0);
    const usual = median(counts.slice(2)) || 0;
    let days = 0;
    while (days < 7 && days < all.length - 3 && counts[days] > Math.max(4 * usual, usual + 20)) days++;
    return { days, count: counts.slice(0, days).reduce((a, b) => a + b, 0) };
}

// The days the slider spans: the hunt's life, past the backfill if skipped.
function domain() { return an.skip ? an.all.slice(an.backfill.days) : an.all; }

function applyPreset(n) {
    const days = domain();
    an.preset = n;
    an.to = days[days.length - 1];
    an.from = n && n < days.length ? days[days.length - n] : days[0];
}

function setRange(n) {
    remember('dc-an-days', n);
    applyPreset(n);
    paintAnalytics();
}

function toggleSkip() {
    an.skip = !an.skip;
    remember('dc-an-skip', an.skip);
    const days = domain();
    if (an.preset != null || an.from < days[0]) applyPreset(an.preset ?? 0);
    paintAnalytics();
}

function togglePlatform(p) {
    toggleIn(an.platforms, p);
    paintAnalytics();
}

function setMode(mode) {
    an.mode = mode;
    an.hidden = [];
    paintContent();
}

function toggleSeries(key) {
    toggleIn(an.hidden, key);
    paintContent();
}

// ─── Slicing ───────────────────────────────────────────────

function outcome(r) {
    if (r.state === 'passed' || r.unpassed) return 'passed';
    if (r.state === 'new') return 'pending';
    return r.state === 'failed' ? 'failed' : 'rejected';
}

function dayKey(sec) {
    const d = new Date(sec * 1000);
    return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
}

// Day keys of the `days` days ending at `end` (seconds), oldest first.
function dayList(end, days) {
    const out = [];
    for (let back = days - 1; back >= 0; back--) out.push(dayKey(end - back * DAY));
    return [...new Set(out)];   // a DST night can name a day twice
}

function shortDay(key) {
    const d = new Date(key + 'T12:00:00');
    return d.toLocaleDateString(LOCALE, { day: 'numeric', month: 'short' });
}

function longDay(key) {
    return new Date(key + 'T12:00:00').toLocaleDateString(LOCALE, { weekday: 'short', day: 'numeric', month: 'short' });
}

function summarize(rows) {
    const s = { matched: rows.length, passed: 0, decided: 0, pending: 0, relevantKnown: 0, relevant: 0, good: 0,
                bad: 0, rated: 0, shortlisted: 0, seen: 0, notified: 0, ranks: [] };
    for (const r of rows) {
        const o = outcome(r);
        if (o === 'passed') {
            s.passed++;
            if (r.seen) s.seen++;
            if (r.label === 'good') s.good++;
            if (r.label === 'bad') s.bad++;
            if (r.label) s.rated++;
        }
        if (o === 'pending') s.pending++; else s.decided++;
        if (r.relevant != null) {
            s.relevantKnown++;
            if (r.relevant) s.relevant++;
        }
        if (r.shortlisted) s.shortlisted++;
        if (r.notified) s.notified++;
        if (r.rank != null) s.ranks.push(r.rank);
    }
    s.passRate = s.decided ? s.passed / s.decided : null;
    s.relevance = s.relevantKnown ? s.relevant / s.relevantKnown : null;
    s.precision = s.good + s.bad ? s.good / (s.good + s.bad) : null;
    return s;
}

function median(values) {
    if (!values.length) return null;
    const v = [...values].sort((a, b) => a - b), m = v.length >> 1;
    return v.length % 2 ? v[m] : (v[m - 1] + v[m]) / 2;
}

function pct(v, digits) { return v == null ? '—' : num(100 * v, digits ?? 0) + '%'; }

// ─── The filters and the timeframe slider ──────────────────

function paintAnalytics() {
    paintTop();
    paintContent();
}

function paintTop() {
    const d = an.data, days = domain(), bf = an.backfill;
    const platforms = [...new Set(d.rows.map(r => r.source))].sort();
    an.platforms = an.platforms.filter(p => platforms.includes(p));
    const pick = p => !an.platforms.length || an.platforms.includes(p);
    const per = {};
    for (const r of d.rows) if (pick(r.source)) per[r.day] = (per[r.day] || 0) + 1;
    const counts = days.map(k => per[k] || 0), max = Math.max(1, ...counts), last = Math.max(1, days.length - 1);
    const i0 = days.indexOf(an.from), i1 = days.indexOf(an.to);
    document.getElementById('an-top').innerHTML = '<div class="an-filters">'
        + '<div class="seg" role="group" aria-label="Timeframe">' + AN_RANGES.map(([v, l]) => '<button class="'
            + (an.preset === v ? 'on' : '') + '" onclick="setRange(' + v + ')">' + l + '</button>').join('') + '</div>'
        + (platforms.length > 1 ? '<div class="fchips">' + platforms.map(p => '<button class="chip pchip'
            + (an.platforms.includes(p) ? ' on' : '') + '" onclick="togglePlatform(' + esc(JSON.stringify(p)) + ')">'
            + '<i style="background:' + platformColor(p) + '"></i>' + esc(p) + '</button>').join('')
            + (an.platforms.length ? '<button class="chip ghost" onclick="an.platforms=[];paintAnalytics()">All platforms'
                + '</button>' : '') + '</div>' : '')
        + (bf.days ? '<button class="chip skip' + (an.skip ? ' on' : '') + '" onclick="toggleSkip()" title="The first '
            + (bf.days > 1 ? bf.days + ' days' : 'day') + ' brought in ' + num(bf.count, 0) + ' listings already on '
            + 'offer when the hunt started">' + (an.skip ? 'Start-up backfill left out' : 'Leave out start-up backfill')
            + ' · ' + num(bf.count, 0) + '</button>' : '')
        + '</div>'
        + '<div class="tf" style="--n:' + last + '">'
        + '<div class="tf-plot" aria-hidden="true">' + counts.map((c, i) => '<i data-i="' + i + '" class="'
            + (i >= i0 && i <= i1 ? 'in' : '') + (!an.skip && i < bf.days ? ' bf' : '') + '" style="left:calc(9px + (100% - 18px) * '
            + (days.length > 1 ? i / last : 0.5) + ');height:' + (c ? Math.max(6, 100 * c / max) : 0) + '%"></i>').join('')
        + '</div><div class="tf-range"><div class="tf-fill" id="tf-fill"></div>'
        + '<input type="range" id="tf-a" min="0" max="' + last + '" value="' + i0 + '" aria-label="From"'
        + ' oninput="slide(this, true)" onchange="slideDone()">'
        + '<input type="range" id="tf-b" min="0" max="' + last + '" value="' + i1 + '" aria-label="To"'
        + ' oninput="slide(this, false)" onchange="slideDone()"></div>'
        + '<div class="tf-labels"><span id="tf-from"></span><span id="tf-span" class="muted"></span>'
        + '<span id="tf-to"></span></div></div>';
    markSlider();
}

// The slider moves; the page follows at most once a frame.
function slide(input, isFrom) {
    const days = domain(), a = document.getElementById('tf-a'), b = document.getElementById('tf-b');
    if (+a.value > +b.value) input.value = isFrom ? b.value : a.value;   // the thumbs never cross
    an.from = days[+a.value];
    an.to = days[+b.value];
    const span = days.length - +a.value, atEnd = +b.value === days.length - 1;
    an.preset = !atEnd ? null : +a.value === 0 ? 0 : AN_RANGES.some(([n]) => n === span) ? span : null;
    document.querySelectorAll('.an-filters .seg button').forEach((btn, k) =>
        btn.classList.toggle('on', AN_RANGES[k][0] === an.preset));
    markSlider();
    if (!slide.queued) {
        slide.queued = true;
        requestAnimationFrame(() => {
            slide.queued = false;
            paintContent();
        });
    }
}

function slideDone() { remember('dc-an-days', an.preset); }

function markSlider() {
    const days = domain(), i0 = days.indexOf(an.from), i1 = days.indexOf(an.to), last = Math.max(1, days.length - 1);
    document.querySelectorAll('.tf-plot i').forEach(el => el.classList.toggle('in', +el.dataset.i >= i0 && +el.dataset.i <= i1));
    // Thumbs on one spot: the one that can still move goes on top.
    document.getElementById('tf-a').style.zIndex = i0 === i1 && i0 > last / 2 ? 2 : '';
    const fill = document.getElementById('tf-fill');
    fill.style.left = 'calc(9px + (100% - 18px) * ' + i0 / last + ')';
    fill.style.right = 'calc(9px + (100% - 18px) * ' + (1 - i1 / last) + ')';
    document.getElementById('tf-from').textContent = longDay(an.from);
    document.getElementById('tf-to').textContent = longDay(an.to);
    document.getElementById('tf-span').textContent = (i1 - i0 + 1) + (i1 > i0 ? ' days' : ' day');
}

// ─── Paint ─────────────────────────────────────────────────

function paintContent() {
    dropCharts();
    const d = an.data, el = document.getElementById('an-content'), all = domain();
    const pick = p => !an.platforms.length || an.platforms.includes(p);
    const days = all.slice(all.indexOf(an.from), all.indexOf(an.to) + 1);
    an.span = days.length;
    // The same number of days just before, when the hunt was already running
    // then; otherwise there is nothing fair to compare against.
    const before = all.indexOf(an.from) >= an.span ? all.slice(all.indexOf(an.from) - an.span, all.indexOf(an.from)) : null;
    const within = (r, ks) => r.day >= ks[0] && r.day <= ks[ks.length - 1];
    const inRange = d.rows.filter(r => within(r, days)), cur = inRange.filter(r => pick(r.source));
    const S = summarize(cur), P = before ? summarize(d.rows.filter(r => within(r, before) && pick(r.source))) : null;
    const dayIn = (k, ks) => k >= ks[0] && k <= ks[ks.length - 1];
    const runs = d.runs.filter(r => pick(r[1]) && dayIn(r[0], days));
    const aiCur = d.ai.filter(r => pick(r[1]) && dayIn(r[0], days));
    const aiPrev = before ? d.ai.filter(r => pick(r[1]) && dayIn(r[0], before)) : null;
    const byDay = {};
    for (const r of cur) (byDay[r.day] ||= []).push(r);
    const perDay = fn => days.map(day => fn(byDay[day] || []));
    const pv = k => (P ? P[k] : null);

    el.innerHTML = '<p class="an-note muted">' + num(cur.length, 0) + ' listings over ' + an.span
        + (an.span > 1 ? ' days' : ' day') + (P ? ', compared with the ' + an.span + ' days before' : '')
        + (an.skip && an.backfill.days ? '; the start-up backfill is left out' : '') + '.</p>'
        + healthCard(d, S, P, runs, cur)
        + '<div class="kpis">'
        + kpi('Matched', num(S.matched, 0), num(S.matched / an.span, 1) + ' a day', S.matched, pv('matched'), true,
              sparkline(perDay(rs => rs.length), 'var(--peri)'))
        + kpi('Passed', num(S.passed, 0), pct(S.passRate, 1) + ' of judged', S.passed, pv('passed'), true,
              sparkline(perDay(rs => rs.filter(r => outcome(r) === 'passed').length), 'var(--mint)'))
        + kpi('Relevant', pct(S.relevance), S.relevantKnown ? num(S.relevant, 0) + ' of ' + num(S.relevantKnown, 0)
              + ' checked' : 'not checked by this hunt', S.relevance, pv('relevance'), true,
              sparkline(perDay(rs => { const k = rs.filter(r => r.relevant != null);
                                       return k.length ? k.filter(r => r.relevant).length / k.length : 0; }),
                        'var(--peri)'))
        + kpi('Precision', pct(S.precision), S.rated ? S.rated + ' of ' + S.passed + ' passes labelled'
              : 'label passes good or bad to measure it', S.precision, pv('precision'), true, '')
        + kpi('Shortlisted', num(S.shortlisted, 0), S.passed ? pct(S.seen / S.passed) + ' of passes seen' : '',
              S.shortlisted, pv('shortlisted'), true, '')
        + aiKpi(aiCur, aiPrev)
        + '</div>'
        + '<div class="an-grid">'
        + '<div class="card wide"><div class="card-head"><h3>Activity</h3><div class="seg sm">'
        + [['outcome', 'By outcome'], ['platform', 'By platform']].map(([v, l]) => '<button class="'
            + (an.mode === v ? 'on' : '') + '" onclick="setMode(\'' + v + '\')">' + l + '</button>').join('')
        + '</div></div><p class="hint">Listings matched per day, ' + (an.mode === 'outcome'
            ? 'by what became of them.' : 'by the platform they came from.') + ' Click a legend entry to hide it.</p>'
        + activitySeries(cur, days).legend + '<div id="an-activity" class="chart-box"></div></div>'
        + '<div class="card"><h3>Funnel</h3><p class="hint">How many of the matched listings got past each step.</p>'
        + funnelHtml(cur, d.steps, S) + '</div>'
        + '<div class="card"><h3>Why listings stop</h3><p class="hint">The most common reasons, numbers folded '
        + 'together.</p>' + stopsHtml(cur) + '</div>'
        + '<div class="card wide flushable"><h3>Platforms</h3><p class="hint">Click a row to look at that platform '
        + 'alone.</p>' + platformTable(inRange, d.runs.filter(r => dayIn(r[0], days)),
                                       [...new Set(d.rows.map(r => r.source))].sort()) + '</div>'
        + '<div class="card"><h3>Rank distribution</h3><p class="hint">Ranks of judged listings'
        + (ws.hunt.threshold != null ? ', with today\'s pass threshold.' : '.') + '</p>'
        + (S.ranks.length ? '<div id="an-rank" class="chart-box"></div>' : '<div class="empty sm">No ranked listings.</div>')
        + '</div>'
        + '<div class="card"><h3>Prices</h3><p class="hint">Asking prices of matched listings; the top 5% are left '
        + 'out so a few outliers do not flatten the rest.</p><div id="an-price" class="chart-box"></div></div>'
        + '<div class="card"><h3>Searches</h3><p class="hint">Queries this hunt sent per day. Listings also arrive '
        + 'through shared searches and alert e-mails, which are not counted here.</p>'
        + (runs.length ? '<div id="an-runs" class="chart-box"></div>' : '<div class="empty sm">No searches in range.</div>')
        + '</div>'
        + '<div class="card"><h3>AI calls</h3><p class="hint">Model judgements per day.</p>'
        + (aiCur.length ? '<div id="an-ai" class="chart-box"></div>' : '<div class="empty sm">No AI calls in range.</div>')
        + '</div>'
        + '<div class="card wide"><h3>When listings appear</h3><p class="hint">New matches by weekday and hour, '
        + 'your time. Hover a cell for its count.</p>' + heatmapHtml(cur) + '</div>'
        + termsHtml(cur)
        + '</div>';

    bindTips(el);
    const act = activitySeries(cur, days);
    columnChart(document.getElementById('an-activity'), {
        labels: days.map(shortDay), titles: days.map(longDay),
        series: act.series.filter(s => !an.hidden.includes(s.key)), height: 220, aria: 'Listings matched per day',
    });
    if (S.ranks.length) rankChart(cur);
    priceChart(cur);
    if (runs.length) runsChart(runs, days);
    if (aiCur.length) aiChart(aiCur, days);
}

// ─── Health ────────────────────────────────────────────────

function healthCard(d, S, P, runs, cur) {
    const checks = [];
    const add = (sev, title, text) => checks.push({ sev, title, text });
    const last = parseUtc(d.last_run);
    const since = last ? (Date.now() - last.getTime()) / 3600000 : null;
    if (!ws.hunt.enabled) add('idle', 'Paused', 'The hunt does not search until it is switched on again.');
    else if (since == null) add('bad', 'Never searched', 'No search has run for this hunt yet.');
    else add(since > 24 ? 'bad' : since > 6 ? 'warn' : 'good', 'Last searched ' + relativeTime(d.last_run),
             since > 24 ? 'Nothing ran in a day: check its sources on the Activity screen.' : 'Searching on schedule.');
    const queries = runs.reduce((n, r) => n + r[2], 0), errors = runs.reduce((n, r) => n + r[3], 0);
    if (queries) {
        const rate = errors / queries;
        add(rate > 0.5 ? 'bad' : rate > 0.1 ? 'warn' : 'good', pct(rate) + ' of searches failed',
            num(errors, 0) + ' of ' + num(queries, 0) + ' queries errored in this range.');
    }
    if (!S.matched) add('warn', 'Nothing found', 'No listing matched in this range.');
    else if (P && P.matched >= 10) {
        const change = S.matched / P.matched - 1;
        add(change < -0.5 ? 'warn' : 'good', 'Finds ' + (change >= 0 ? 'up ' : 'down ') + pct(Math.abs(change)),
            num(S.matched / an.span, 1) + ' a day against ' + num(P.matched / an.span, 1) + ' the period before.');
    }
    if (S.relevance != null && S.relevantKnown >= 10)
        add(S.relevance < 0.3 ? 'bad' : S.relevance < 0.6 ? 'warn' : 'good', pct(S.relevance) + ' relevant',
            S.relevance < 0.6 ? 'Many finds are not what is hunted: refine the search terms.'
                              : 'The searches mostly find the right things.');
    if (S.decided && !S.passed) add('warn', 'Nothing passed', 'The bar may be too high; see the rank distribution.');
    else if (S.passed) add('good', num(S.passed / an.span, 1) + ' passes a day', pct(S.passRate, 1)
                                                                                + ' of judged listings pass.');
    const stuck = cur.filter(r => r.state === 'new' && r.at < d.now - 3600).length;
    if (stuck) add('warn', num(stuck, 0) + ' waiting over an hour', 'Listings are queued for judging longer than usual.');
    if (S.passed >= 5 && !S.rated) add('idle', 'No feedback yet', 'Label passes good or bad to measure precision.');
    else if (S.precision != null) add(S.precision < 0.5 ? 'warn' : 'good', pct(S.precision) + ' precision',
                                      S.good + ' good, ' + S.bad + ' bad among labelled passes.');
    const rank = { bad: 3, warn: 2, good: 1, idle: 0 };
    const worst = checks.reduce((w, c) => (rank[c.sev] > rank[w] ? c.sev : w), 'idle');
    const word = { bad: 'Needs attention', warn: 'Worth a look', good: 'Healthy', idle: 'Idle' }[worst];
    return '<div class="card health sev-' + worst + '"><div class="health-head"><i class="dot ' + DOT[worst] + '"></i>'
        + '<h3>' + word + '</h3><span class="muted">' + checks.filter(c => c.sev === 'good').length + ' of '
        + checks.length + ' checks fine</span></div><div class="checks">'
        + checks.sort((a, b) => rank[b.sev] - rank[a.sev]).map(c => '<div class="check sev-' + c.sev + '"><span class="ic">'
            + { good: '✓', warn: '!', bad: '✕', idle: '–' }[c.sev] + '</span><div><b>' + esc(c.title) + '</b>'
            + '<div class="muted">' + esc(c.text) + '</div></div></div>').join('') + '</div></div>';
}

// ─── Headline numbers ──────────────────────────────────────

function kpi(label, value, sub, now, before, upIsGood, spark) {
    let delta = '';
    if (now != null && before != null && before !== 0) {
        const change = now / before - 1, up = change > 0;
        const tone = Math.abs(change) < 0.02 ? '' : up === upIsGood ? 'good' : 'bad';
        delta = '<span class="delta ' + tone + '" title="against the ' + an.span + ' days before">'
            + (up ? '▲ ' : change < 0 ? '▼ ' : '') + pct(Math.abs(change)) + '</span>';
    }
    return '<div class="kpi"><div class="eyebrow">' + esc(label) + '</div><div class="kpi-v">' + esc(value) + delta
        + '</div><div class="hint">' + esc(sub) + '</div>' + (spark || '') + '</div>';
}

function aiKpi(cur, prev) {
    const calls = cur.reduce((n, r) => n + r[2], 0), before = prev ? prev.reduce((n, r) => n + r[2], 0) : null;
    const cost = cur.some(r => r[3] != null) ? cur.reduce((n, r) => n + (r[3] || 0), 0) : null;
    return kpi('AI calls', num(calls, 0), cost != null ? '$' + cost.toFixed(2) + ' spent' : 'cost not reported',
               calls, before, false, '');
}

// ─── Charts ────────────────────────────────────────────────

function activitySeries(rows, days) {
    let series;
    const idx = Object.fromEntries(days.map((k, i) => [k, i]));
    if (an.mode === 'outcome') {
        series = OUTCOMES.map(o => ({ ...o, values: days.map(() => 0) }));
        const at = Object.fromEntries(series.map(s => [s.key, s]));
        for (const r of rows) {
            const i = idx[dayKey(r.at)];
            if (i != null) at[outcome(r)].values[i]++;
        }
        series = series.filter(s => s.values.some(Boolean));
    } else {
        const by = {};
        for (const r of rows) {
            const i = idx[dayKey(r.at)];
            if (i == null) continue;
            (by[r.source] ||= days.map(() => 0))[i]++;
        }
        // Largest at the base; the colour stays the platform's whatever the order.
        series = Object.entries(by).sort((a, b) => b[1].reduce((x, y) => x + y) - a[1].reduce((x, y) => x + y))
            .map(([p, values]) => ({ key: p, label: p, color: platformColor(p), values }));
    }
    return { series, legend: legendHtml(series, an.hidden, 'toggleSeries') };
}

function funnelHtml(rows, steps, S) {
    const stopped = {};
    for (const r of rows) if (outcome(r) === 'rejected' || outcome(r) === 'failed')
        if (!r.unpassed) stopped[r.by || 'unknown'] = (stopped[r.by || 'unknown'] || 0) + 1;
    let left = rows.length;
    const bars = [{ label: 'Matched', value: left, color: 'var(--peri)' }];
    for (const step of steps.concat(Object.keys(stopped).filter(k => !steps.includes(k)))) {
        const lost = stopped[step] || 0;
        if (!lost) continue;
        left -= lost;
        bars.push({ label: 'Past ' + humanize(step).toLowerCase(), value: left, color: 'var(--peri)',
                    sub: '−' + num(lost, 0) });
    }
    bars.push({ label: 'Passed', value: S.passed, color: 'var(--mint)', sub: S.pending ? num(S.pending, 0) + ' waiting' : '' });
    bars.push({ label: 'Alerted', value: S.notified, color: 'var(--mint)' });
    bars.push({ label: 'Shortlisted', value: S.shortlisted, color: 'var(--mint)' });
    const top = Math.max(1, rows.length);
    return hbarChart(bars.map(b => ({ ...b, text: num(b.value, 0) + '  ·  ' + pct(b.value / top),
                                      tip: b.label + tipLine('Listings', num(b.value, 0))
                                           + tipLine('Of matched', pct(b.value / top, 1))
                                           + (b.sub ? tipLine('Change', b.sub) : '') })));
}

function stopsHtml(rows) {
    const reasons = {};
    for (const r of rows) {
        const o = outcome(r);
        if ((o === 'rejected' || o === 'failed') && !r.unpassed) {
            const key = (r.by || 'unknown') + '\u0000' + (r.reason || 'no reason recorded');
            reasons[key] = (reasons[key] || 0) + 1;
        }
    }
    const top = Object.entries(reasons).sort((a, b) => b[1] - a[1]).slice(0, 9);
    if (!top.length) return '<div class="empty sm">Nothing stopped in this range.</div>';
    const total = Object.values(reasons).reduce((a, b) => a + b, 0);
    return hbarChart(top.map(([key, n]) => {
        const [by, raw] = key.split('\u0000'), reason = raw.replace(/#/g, '…');
        return { label: reason, sub: humanize(by), value: n, color: 'var(--dim)',
                 text: num(n, 0), tip: reason + tipLine('Listings', num(n, 0)) + tipLine('Of all stops', pct(n / total, 1))
                                       + tipLine('Stopped by', humanize(by)) };
    }));
}

function platformTable(rows, runs, platforms) {
    if (!platforms.length) return '<div class="empty sm">No listings in range.</div>';
    const total = Math.max(1, rows.length);
    const stats = platforms.map(p => {
        const rs = rows.filter(r => r.source === p), s = summarize(rs);
        const q = runs.filter(r => r[1] === p);
        const queries = q.reduce((n, r) => n + r[2], 0), errors = q.reduce((n, r) => n + r[3], 0);
        return { p, s, price: median(rs.map(r => r.price).filter(v => v != null)),
                 rank: s.ranks.length ? s.ranks.reduce((a, b) => a + b, 0) / s.ranks.length : null, queries, errors };
    }).sort((a, b) => b.s.matched - a.s.matched);
    const max = Math.max(1, ...stats.map(x => x.s.matched));
    return '<div class="table-scroll"><table class="ptable"><thead><tr><th>Platform</th><th>Matched</th>'
        + '<th class="num">Share</th><th class="num">Passed</th><th class="num">Pass rate</th><th class="num">Relevant</th>'
        + '<th class="num">Median price</th><th class="num">Avg rank</th><th class="num">Searches</th>'
        + '<th class="num">Failed</th></tr></thead><tbody>'
        + stats.map(x => '<tr class="' + (an.platforms.includes(x.p) ? 'on' : '') + '" tabindex="0"'
            + ' onclick="togglePlatform(' + esc(JSON.stringify(x.p)) + ')"'
            + ' onkeydown="if(event.key===\'Enter\')this.click()">'
            + '<td><span class="swatch" style="background:' + platformColor(x.p) + '"></span>' + esc(x.p) + '</td>'
            + '<td class="bar-cell"><div class="cell-bar"><i style="width:' + (100 * x.s.matched / max).toFixed(1)
                + '%;background:' + platformColor(x.p) + '"></i></div><b>' + num(x.s.matched, 0) + '</b></td>'
            + '<td class="num">' + pct(x.s.matched / total) + '</td>'
            + '<td class="num">' + num(x.s.passed, 0) + '</td>'
            + '<td class="num">' + pct(x.s.passRate, 1) + '</td>'
            + '<td class="num">' + pct(x.s.relevance) + '</td>'
            + '<td class="num">' + (x.price != null ? esc(money(x.price)) : '—') + '</td>'
            + '<td class="num">' + num(x.rank, 0) + '</td>'
            + '<td class="num">' + (x.queries ? num(x.queries, 0) : '—') + '</td>'
            + '<td class="num' + (x.queries && x.errors / x.queries > 0.1 ? ' bad' : '') + '">'
            + (x.queries ? pct(x.errors / x.queries) : '—') + '</td></tr>').join('')
        + '</tbody></table></div>';
}

function passSplit(rows, binOf, n) {
    const passed = Array(n).fill(0), other = Array(n).fill(0);
    for (const r of rows) {
        const b = binOf(r);
        if (b == null || b < 0 || b >= n) continue;
        (outcome(r) === 'passed' ? passed : other)[b]++;
    }
    return [{ label: 'Not passed', color: 'var(--peri)', values: other },
            { label: 'Passed', color: 'var(--mint)', values: passed }];
}

function rankChart(rows) {
    const n = 20, labels = Array.from({ length: n }, (_, i) => String(i * 5));
    const bar = ws.hunt.threshold;
    columnChart(document.getElementById('an-rank'), {
        labels, titles: labels.map((l, i) => 'Rank ' + l + '–' + (i === n - 1 ? 100 : i * 5 + 4)),
        series: passSplit(rows.filter(r => r.rank != null), r => Math.min(n - 1, Math.floor(r.rank / 5)), n),
        ticksEvery: 4, marker: bar != null ? { at: bar / 5, label: 'bar ' + num(bar, 0) } : null,
        aria: 'Rank distribution',
    });
}

function priceChart(rows) {
    const el = document.getElementById('an-price');
    const prices = rows.map(r => r.price).filter(v => v != null && v > 0).sort((a, b) => a - b);
    if (prices.length < 3) {
        el.innerHTML = '<div class="empty sm">Too few prices.</div>';
        return;
    }
    const lo = prices[0], hi = prices[Math.floor(0.95 * (prices.length - 1))];
    const step = niceStep(Math.max(hi - lo, 1), 14), from = Math.floor(lo / step) * step;
    const n = Math.max(1, Math.ceil((hi - from) / step + 1e-9));
    const label = v => compact(v);
    columnChart(el, {
        labels: Array.from({ length: n }, (_, i) => label(from + i * step)),
        titles: Array.from({ length: n }, (_, i) => money(from + i * step) + ' – ' + money(from + (i + 1) * step)),
        series: passSplit(rows.filter(r => r.price != null && r.price <= hi), r => Math.floor((r.price - from) / step), n),
        aria: 'Price distribution',
    });
}

function heatmapHtml(rows) {
    if (!rows.length) return '<div class="empty sm">No listings in range.</div>';
    const m = WEEKDAYS.map(() => Array(24).fill(0));
    for (const r of rows) {
        const d = new Date(r.at * 1000);
        m[(d.getDay() + 6) % 7][d.getHours()]++;
    }
    return heatmap(m, WEEKDAYS, Array.from({ length: 24 }, (_, h) => (h % 3 ? '' : String(h))),
                   (r, c, v) => WEEKDAYS[r] + ' ' + String(c).padStart(2, '0') + ':00–' + String(c + 1).padStart(2, '0')
                                + ':00' + tipLine('New matches', v));
}

function runsChart(runs, days) {
    const idx = Object.fromEntries(days.map((k, i) => [k, i]));
    const ok = days.map(() => 0), bad = days.map(() => 0), found = days.map(() => 0), fresh = days.map(() => 0);
    for (const [day, , n, e, f, nw] of runs) {
        const i = idx[day];
        if (i == null) continue;
        ok[i] += n - e;
        bad[i] += e;
        found[i] += f;
        fresh[i] += nw;
    }
    columnChart(document.getElementById('an-runs'), {
        labels: days.map(shortDay), totalLabel: 'Queries',
        series: [{ label: 'Succeeded', color: 'var(--peri)', values: ok }, { label: 'Failed', color: 'var(--rose)', values: bad }],
        extra: i => tipLine('Listings seen', num(found[i], 0)) + tipLine('New to the site', num(fresh[i], 0)),
        aria: 'Searches per day',
    });
}

function aiChart(rows, days) {
    const idx = Object.fromEntries(days.map((k, i) => [k, i]));
    const calls = days.map(() => 0), cost = days.map(() => null);
    for (const [day, , n, c] of rows) {
        const i = idx[day];
        if (i == null) continue;
        calls[i] += n;
        if (c != null) cost[i] = (cost[i] || 0) + c;
    }
    columnChart(document.getElementById('an-ai'), {
        labels: days.map(shortDay), series: [{ label: 'Calls', color: 'var(--lilac)', values: calls }],
        extra: i => (cost[i] != null ? tipLine('Cost', '$' + cost[i].toFixed(2)) : ''), aria: 'AI calls per day',
    });
}

function termsHtml(rows) {
    const by = {};
    for (const r of rows) {
        if (!r.term) continue;
        const t = (by[r.term] ||= { term: r.term, matched: 0, passed: 0, relevant: 0, known: 0 });
        t.matched++;
        if (outcome(r) === 'passed') t.passed++;
        if (r.relevant != null) {
            t.known++;
            if (r.relevant) t.relevant++;
        }
    }
    const terms = Object.values(by).sort((a, b) => b.passed - a.passed || b.matched - a.matched).slice(0, 12);
    if (!terms.length) return '';
    return '<div class="card wide"><h3>Search terms</h3><p class="hint">The terms that found this range\'s listings, '
        + 'best payers first. All terms and their sampling scores are on the Pipeline tab.</p>'
        + '<div class="table-scroll"><table><thead><tr><th>Term</th><th class="num">Matched</th><th class="num">Passed</th>'
        + '<th class="num">Pass rate</th><th class="num">Relevant</th></tr></thead><tbody>'
        + terms.map(t => '<tr><td>' + esc(t.term) + '</td><td class="num">' + t.matched + '</td><td class="num">'
            + t.passed + '</td><td class="num">' + pct(t.passed / t.matched) + '</td><td class="num">'
            + (t.known ? pct(t.relevant / t.known) : '—') + '</td></tr>').join('') + '</tbody></table></div></div>';
}
