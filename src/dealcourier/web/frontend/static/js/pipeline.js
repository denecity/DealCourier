// Pipeline: what each component did with the last week's listings and why
// listings stopped, what the AI cost, the pass threshold and its calibrator,
// Re-judge all, and the search terms of a hunt that searches by text.

async function renderPipeline(body) {
    body.innerHTML = '<div class="page"><span class="spinner"></span> Loading…</div>';
    const id = ws.id;
    const [p, terms] = await Promise.all([api('/hunts/' + id + '/pipeline'), api('/search-items/' + id + '/terms')]);
    if (!ws || ws.id !== id || ws.tab !== 'pipeline') return;
    if (p.error) {
        body.innerHTML = '<div class="empty">' + esc(p.error) + '</div>';
        return;
    }
    const ai = p.ai;
    body.innerHTML = '<div class="page">'
        + '<div class="card stat-strip">'
        + statLine('Matched in ' + p.days + ' days', p.matched) + statLine('Passed', p.passed, 'good')
        + statLine('Waiting to be judged', p.pending)
        + statLine('AI calls', ai.calls, '', ai.cost_usd != null ? '$' + ai.cost_usd.toFixed(2)
                   : 'cost not reported by the provider') + '</div>'
        + '<p class="hint">Trends, platforms and health over time are on the <a href="#/hunt/' + id
        + '/analytics">Analytics</a> tab.</p>'
        + '<h3 class="section">Components, last ' + p.days + ' days</h3>'
        + '<div class="pipe">' + p.components.map(componentCard).join('') + '</div>'
        + (p.unrecorded ? '<p class="hint">' + p.unrecorded + ' listings were decided before the deciding '
                          + 'component was recorded.</p>' : '')
        + calibratorCard(ws.hunt)
        + '<div class="card"><h3>Re-judge all</h3><p class="hint">Judges every listing of this hunt again under '
        + 'today\'s settings. Earlier judgements are kept and nothing is alerted again. Each listing that '
        + 'reaches the model costs its AI calls again.</p><div class="row"><button class="btn danger"'
        + ' onclick="rejudgeAll()">Re-judge all</button><span id="rejudge-msg" class="muted"></span></div></div>'
        + termsCard(terms) + '</div>';
}

function statLine(label, value, cls, hint) {
    return '<div class="stat"><div class="eyebrow">' + esc(label) + '</div><div class="v ' + (cls || '') + '">'
        + esc(String(value ?? '—')) + '</div>' + (hint ? '<div class="hint">' + esc(hint) + '</div>' : '') + '</div>';
}

function componentCard(c) {
    const through = c.reached ? Math.round(100 * (c.reached - c.stopped) / c.reached) : 0;
    return '<div class="card comp"><div class="row"><b>' + esc(humanize(c.name)) + '</b>'
        + '<span class="pill' + (c.cost === 'ai' || c.cost === 'vision' ? ' info' : '') + '">' + esc(c.cost) + '</span>'
        + '<span class="right muted">' + c.reached + ' in' + (c.stopped ? ' · <b class="bad">' + c.stopped
            + ' stopped</b>' : '') + (c.filled != null ? ' · ' + c.filled + ' filled' : '') + '</span></div>'
        + '<div class="track thin"><i style="width:' + through + '%"></i></div>'
        + c.reasons.map(([reason, n]) => kv(reason, n)).join('')
        + (c.produces.length ? '<div class="hint">Writes ' + esc(c.produces.join(', ')) + '</div>' : '') + '</div>';
}

function calibratorCard(h) {
    const d = h.decide || {}, cal = h.calibration;
    return '<div class="card"><h3>Pass threshold</h3><p class="hint">A listing passes when its rank, the '
        + 'weighted mean of its ratings (weights are in Settings), reaches the threshold: a fixed minimum, or '
        + 'with a target, the rank that would have given that many passes a day over the last 90 days, '
        + 'recalibrated daily from stored ratings.</p><div class="fields">'
        + '<div class="field"><label for="p-target">Target passes per day</label><input id="p-target" type="number"'
        + ' step="0.5" min="0" placeholder="none" value="' + esc(d.target_per_day ?? '') + '"></div>'
        + '<div class="field"><label for="p-min">Minimum rank</label><input id="p-min" type="number" step="1"'
        + ' placeholder="none" value="' + esc(d.min_rank ?? '') + '"></div></div>'
        + '<p>Threshold now: <b>' + (h.threshold != null ? num(h.threshold, 1) : 'none, every judged listing passes')
        + '</b>' + (cal ? ' <span class="muted">· calibrated on ' + cal.ranked + ' ranked listings over '
                          + cal.days + ' days</span>' : '') + '</p>'
        + '<div class="row"><button class="btn sm" onclick="previewCalibration()">Preview on the last week</button>'
        + '<button class="btn sm primary" onclick="saveDecide()">Save</button><span id="cal-msg" class="muted"></span></div>'
        + '<div id="cal-preview"></div></div>';
}

async function previewCalibration() {
    const target = document.getElementById('p-target').value, out = document.getElementById('cal-preview');
    if (!target) {
        out.innerHTML = '<p class="hint">Set a target to preview it.</p>';
        return;
    }
    const r = await api('/search-items/' + ws.id + '/calibration?target=' + encodeURIComponent(target) + '&days=7');
    if (r.error) {
        out.innerHTML = '<p class="hint">' + esc(r.error) + '</p>';
        return;
    }
    // Each day is judged with the threshold calibrated on the days before it.
    out.innerHTML = '<p>' + (r.threshold != null ? 'Threshold ' + num(r.threshold, 1)
                             : 'No threshold yet: fewer than 10 ranked listings')
        + (r.mean_passes != null ? ' · ' + num(r.mean_passes, 1) + ' passes a day on average' : '') + '</p>'
        + '<table><thead><tr><th>Day</th><th class="num">Threshold</th><th class="num">Ranked</th>'
        + '<th class="num">Would pass</th></tr></thead><tbody>' + r.days.map(d => '<tr><td>' + esc(d.day)
            + '</td><td class="num">' + (d.threshold != null ? num(d.threshold, 1) : '—') + '</td><td class="num">'
            + d.ranked + '</td><td class="num">' + (d.passes ?? '—') + '</td></tr>').join('') + '</tbody></table>';
}

async function saveDecide() {
    const value = id => (v => (v === '' ? null : Number(v)))(document.getElementById(id).value);
    const res = await api('/search-items/' + ws.id, 'PUT',
                          { decide: { target_per_day: value('p-target'), min_rank: value('p-min') } });
    if (res.error) return (document.getElementById('cal-msg').textContent = res.error);
    replaceHunt(res);
    renderPipeline(document.getElementById('ws-body'));
}

async function rejudgeAll() {
    if (!confirm('Judge every listing of this hunt again? Each one that reaches the model costs its AI calls.')) return;
    const res = await api('/search-items/' + ws.id + '/rejudge', 'POST');
    document.getElementById('rejudge-msg').textContent = res.error || res.count + ' listings queued.';
}

function termsCard(data) {
    const all = Object.entries((data && data.platforms) || {}).flatMap(([m, rows]) => rows.map(r => ({ ...r, market: m })));
    if (!data || data.error || (!data.pool_size && !all.length)) return '';
    const proven = all.filter(t => t.proven).length;
    return '<div class="card"><div class="row"><h3>Search terms</h3><span class="muted">' + data.pool_size + ' pooled · '
        + proven + ' proven · ' + data.unqueried.length + ' never asked</span><span class="right"></span>'
        + '<button class="btn sm ai" onclick="regenerateTerms()">Regenerate terms</button></div>'
        + '<p class="hint">Each query draws its term by what every term has found so far; uncertain terms '
        + 'still win some draws, so none is dropped for good.</p>'
        + (all.length ? '<table><thead><tr><th>Term</th><th>Source</th><th class="num">Queries</th>'
            + '<th class="num">Relevant</th><th class="num">Found</th><th class="num">Score</th></tr></thead><tbody>'
            + all.sort((a, b) => b.score - a.score).map(t => '<tr><td>' + esc(t.term) + '</td><td class="m-'
                + esc(t.market) + '">' + esc(t.market) + '</td><td class="num">' + t.observations + '</td>'
                + '<td class="num">' + t.relevant + '</td><td class="num">' + t.commits + '</td><td class="num">'
                + (t.proven ? t.score.toFixed(2) : 'untested') + '</td></tr>').join('') + '</tbody></table>' : '')
        + '</div>';
}

async function regenerateTerms() {
    await api('/search-items/' + ws.id + '/regenerate-terms', 'POST');
    renderPipeline(document.getElementById('ws-body'));
}
