// Analytics panel: one search item at a time.
//
// Scoped to a single hunt on purpose. Nearly every rate here is only meaningful
// against one search item — a 12% relevance rate is alarming for a narrow hunt
// and expected for a broad one — so averaging across hunts would produce
// numbers that describe none of them.

async function loadAnalytics() {
    const select = document.getElementById('an-item');
    const res = await fetch(API + '/api/search-items');
    const items = await res.json();

    if (!items.length) {
        document.getElementById('analytics-body').innerHTML =
            '<div class="empty-state"><h3>No search items</h3>'
            + '<p>Create one in Search Config to get analytics.</p></div>';
        return;
    }

    // Keep the current selection across refreshes; default to the first item.
    const previous = select.value;
    select.innerHTML = items.map(i =>
        '<option value="' + i.id + '">' + esc(i.name) + '</option>').join('');
    if (previous && items.some(i => String(i.id) === previous)) select.value = previous;

    await renderAnalytics();
}

async function renderAnalytics() {
    const id = document.getElementById('an-item').value;
    const body = document.getElementById('analytics-body');
    if (!id) return;

    body.innerHTML = '<div class="muted"><span class="spinner"></span> Loading…</div>';
    const res = await fetch(API + '/api/analytics/' + id);
    const d = await res.json();
    if (d.error) {
        body.innerHTML = '<div class="empty-state"><h3>' + esc(d.error) + '</h3></div>';
        return;
    }

    body.innerHTML = [
        headlineCards(d),
        funnelSection(d),
        qualitySection(d),
        platformSection(d),
        runsSection(d),
        termsSection(d),
    ].join('');
}

// ─── Headline numbers ─────────────────────────────────────

function statCard(label, value, hint) {
    return '<div class="stat-card">'
        + '<div class="stat-value">' + esc(String(value)) + '</div>'
        + '<div class="stat-label">' + esc(label) + '</div>'
        + (hint ? '<div class="stat-hint">' + esc(hint) + '</div>' : '')
        + '</div>';
}

function headlineCards(d) {
    const t = d.totals, r = d.rates, q = d.quality;
    return '<div class="stat-grid">'
        + statCard('Listings tracked', t.listings,
                   t.prefiltered + ' rejected on price alone')
        + statCard('Judged by the AI', t.judged,
                   pct(1 - (r.prefiltered_share ?? 0)) + ' of everything scraped')
        + statCard('Right product', pct(r.relevance),
                   t.relevant + ' of ' + t.judged + ' judged')
        + statCard('Good deal too', pct(r.pass_of_relevant),
                   t.relevant_and_passed + ' of ' + t.relevant + ' right-product listings')
        + statCard('Notified', t.notified,
                   pct(r.notified_of_passed) + ' of judged passing listings')
        + statCard('Median confidence',
                   q.median_confidence == null ? '—' : pct(q.median_confidence))
        + statCard('Median value factor', q.median_value_factor == null
                   ? '—' : trim(q.median_value_factor, 2) + 'x',
                   q.median_value_factor_passed == null ? ''
                     : trim(q.median_value_factor_passed, 2) + 'x among passing')
        + statCard('Median distance', q.median_distance_km == null
                   ? '—' : Math.round(q.median_distance_km) + ' km')
        + '</div>';
}

// ─── Funnel ───────────────────────────────────────────────

function funnelSection(d) {
    const t = d.totals;
    const rows = d.funnel.map((step, i) => ({
        label: step.label,
        value: step.value,
        display: step.value,
        colour: CHART_COLOURS[Math.min(i, CHART_COLOURS.length - 1)],
    }));

    // Listings evaluated before `is_relevant` existed carry a pass/fail verdict
    // but no relevance one, so they drop out of the funnel after "reached the
    // model". Saying so beats letting the cliff look like a real result.
    const caveat = t.unjudged
        ? '<p class="chart-note warn">' + t.unjudged + ' listings reached the '
          + 'model before relevance was recorded, so they stop at "reached the '
          + 'model" and every rate below is measured on the remaining '
          + t.judged + '. Run scripts/backfill_relevance.py to close the gap.</p>'
        : '';

    // The one number that tells you which knob to turn.
    let verdict;
    if (!t.judged) {
        verdict = 'Nothing has been evaluated yet.';
    } else if (d.rates.relevance != null && d.rates.relevance < 0.3) {
        verdict = 'Most evaluated listings are the wrong product — the search '
            + 'terms are the thing to fix, not the thresholds.';
    } else if (t.relevant_not_passed > t.passed * 3 && t.relevant_not_passed > 10) {
        verdict = t.relevant_not_passed + ' listings were the right product but '
            + 'failed the price thresholds — the terms are working, the '
            + 'thresholds are tight.';
    } else {
        verdict = 'Terms and thresholds look balanced.';
    }

    return section('Funnel',
        'Where listings drop out, from scraped to notified. Each stage is a '
        + 'subset of the one above it.',
        hBarChart(rows, { labelWidth: 150, title: 'funnel' })
        + '<p class="chart-note">' + esc(verdict) + '</p>'
        + caveat);
}

// ─── Deal quality distributions ───────────────────────────

function histRows(buckets, colour) {
    return buckets.map(b => ({
        label: b.label, value: b.count, display: b.count, colour,
    }));
}

function qualitySection(d) {
    const hasFactors = d.value_factor_hist.some(b => b.count > 0);
    const hasConf = d.confidence_hist.some(b => b.count > 0);
    const hasDist = d.distance_hist.some(b => b.count > 0);

    return section('Evaluation quality',
        'How the AI is scoring things. A confidence distribution bunched at the '
        + 'bottom means the knowledge base is too thin for this category.',
        '<div class="chart-row">'
        + chartBox('Value factor', hasFactors
            ? hBarChart(histRows(d.value_factor_hist, CHART_COLOURS[1]),
                        { labelWidth: 70, title: 'value factor distribution' })
            : chartEmpty('No evaluations yet'))
        + chartBox('Confidence', hasConf
            ? hBarChart(histRows(d.confidence_hist, CHART_COLOURS[2]),
                        { labelWidth: 70, title: 'confidence distribution' })
            : chartEmpty('No evaluations yet'))
        + chartBox('Distance (km)', hasDist
            ? hBarChart(histRows(d.distance_hist, CHART_COLOURS[0]),
                        { labelWidth: 70, title: 'distance distribution' })
            : chartEmpty('No resolvable locations yet'))
        + '</div>');
}

// ─── Platforms ────────────────────────────────────────────

function platformSection(d) {
    if (!d.platforms.length) return '';
    const labels = d.platforms.map(p => p.platform);
    const chart = barChart(labels, [
        { name: 'Scraped', colour: CHART_COLOURS[0], values: d.platforms.map(p => p.listings) },
        { name: 'Right product', colour: CHART_COLOURS[1], values: d.platforms.map(p => p.relevant) },
        { name: 'Passed', colour: CHART_COLOURS[2], values: d.platforms.map(p => p.passed) },
    ], { title: 'listings by platform' });

    const table = '<div class="table-scroll"><table class="term-table">'
        + '<thead><tr><th>Platform</th><th class="num">Scraped</th>'
        + '<th class="num">Judged</th><th class="num">Right product</th>'
        + '<th class="num">Hit rate</th><th class="num">Passed</th></tr></thead><tbody>'
        + d.platforms.map(p => '<tr><td>' + esc(p.platform) + '</td>'
            + '<td class="num">' + p.listings + '</td>'
            + '<td class="num">' + (p.listings - p.prefiltered) + '</td>'
            + '<td class="num">' + p.relevant + '</td>'
            + '<td class="num">' + pct(p.relevance_rate) + '</td>'
            + '<td class="num">' + p.passed + '</td></tr>').join('')
        + '</tbody></table></div>';

    return section('By marketplace',
        'Hit rate is right-product as a share of what the AI actually judged. '
        + 'A marketplace scraping a lot with a low hit rate is costing '
        + 'evaluation budget for little return.',
        chart + table);
}

// ─── Runs over time ───────────────────────────────────────

function runsSection(d) {
    if (!d.runs.length) {
        return section('Runs', 'Nothing has run for this search item yet.',
                       chartEmpty('No scrape runs recorded'));
    }
    const labels = d.runs.map(r => shortTime(r.started_at));

    const volume = lineChart(labels, [
        { name: 'Found', colour: CHART_COLOURS[0], values: d.runs.map(r => r.found) },
        { name: 'New', colour: CHART_COLOURS[1], values: d.runs.map(r => r.new) },
        { name: 'Passed', colour: CHART_COLOURS[2], values: d.runs.map(r => r.passed) },
    ], { title: 'listings per run' });

    const freshness = lineChart(labels, [
        { name: 'Share of scraped listings that were new', colour: CHART_COLOURS[0],
          values: d.runs.map(r => r.new_rate) },
    ], { title: 'new-listing rate', max: 1, yFormat: v => Math.round(v * 100) + '%' });

    const durations = lineChart(labels, [
        { name: 'Run duration (min)', colour: 'var(--yellow)',
          values: d.runs.map(r => r.duration_s == null ? null : r.duration_s / 60) },
    ], { title: 'run duration' });

    const failed = d.runs.filter(r => r.status === 'failed').length;
    const note = failed
        ? failed + ' of the last ' + d.runs.length + ' runs failed — check the Logs tab.'
        : 'All of the last ' + d.runs.length + ' runs completed.';

    return section('Runs over time',
        'The new-listing rate falling towards zero is the hunt catching up with '
        + 'the backlog; after that it only sees genuinely new postings.',
        '<div class="chart-row">'
        + chartBox('Listings per run', volume)
        + chartBox('New-listing rate', freshness)
        + chartBox('Run duration', durations)
        + '</div><p class="chart-note">' + esc(note) + '</p>');
}

// ─── Search terms ─────────────────────────────────────────

function termsSection(d) {
    const t = d.terms;
    if (!t.tracked) {
        return section('Search terms',
            t.pool + ' terms in the pool, none queried yet. Every term is treated '
            + 'as untested and will be queried until it has a track record of '
            + t.min_runs + ' runs.',
            chartEmpty('No term statistics yet'));
    }

    const row = t => ({
        label: t.term + '  (' + t.platform + ')',
        value: t.score,
        display: trim(t.score, 2) + '  ·  ' + t.relevant + '/' + t.commits,
        colour: t.score > 0 ? 'var(--green)' : 'var(--red)',
        note: t.observations + ' runs, ' + t.relevant + ' relevant of '
            + t.commits + ' found',
    });

    // Two different units, which read as a contradiction if not spelled out:
    // the pool counts terms, but scoring is per term *per marketplace*, so the
    // tracked number is legitimately larger than the pool.
    return section('Search terms',
        t.pool + ' terms in the pool, tracked as ' + t.tracked + ' term/marketplace '
        + 'pairs (a term that works on tutti may be worthless on ricardo, so each '
        + 'is scored separately). ' + t.proven + ' have been queried at least '
        + t.min_runs + ' times, which is when a score starts counting — until '
        + 'then a term is treated as untested and always queried. Score is '
        + 'relevant listings per run; the bar label shows relevant/found.',
        '<div class="chart-row">'
        + chartBox('Best performing', hBarChart(t.best.map(row),
            { labelWidth: 200, title: 'best terms', empty: 'None scored yet' }))
        + chartBox('Worst performing', hBarChart(t.worst.map(row),
            { labelWidth: 200, title: 'worst terms', empty: 'None scored yet' }))
        + '</div>');
}

// ─── Layout helpers ───────────────────────────────────────

function section(title, blurb, content) {
    return '<section class="analytics-section">'
        + '<h3>' + esc(title) + '</h3>'
        + (blurb ? '<p class="section-blurb">' + esc(blurb) + '</p>' : '')
        + content + '</section>';
}

function chartBox(title, content) {
    return '<div class="chart-box"><h4>' + esc(title) + '</h4>' + content + '</div>';
}

function shortTime(iso) {
    if (!iso) return '—';
    const d = new Date(iso + (iso.endsWith('Z') ? '' : 'Z'));
    return String(d.getDate()).padStart(2, '0') + '.'
        + String(d.getMonth() + 1).padStart(2, '0') + ' '
        + String(d.getHours()).padStart(2, '0') + ':'
        + String(d.getMinutes()).padStart(2, '0');
}
