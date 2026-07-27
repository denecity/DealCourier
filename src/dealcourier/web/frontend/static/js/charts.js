// Minimal inline-SVG chart builders.
//
// Hand-rolled rather than pulling in a charting library: DealCourier is a
// self-hosted app that has to work with no internet connection, so a CDN script
// tag is not an option and vendoring a full chart library would be more code
// than the handful of shapes below.
//
// Every colour comes from a CSS variable so charts follow the theme picker.
// Nothing here touches the DOM directly — each function returns an SVG string
// the caller inserts, which keeps them trivially testable and side-effect free.

// Must match the names defined per theme in css/themes.css, or every chart
// silently renders black.
//
// `--accent` is deliberately NOT in here. It is the theme's signature colour and
// several themes set it equal to one of these: cyberpunk's accent IS --yellow
// and matrix's IS --green, so a series using accent alongside them renders two
// lines in the same colour with no way to tell them apart.
const CHART_COLOURS = ['var(--blue)', 'var(--green)', 'var(--yellow)', 'var(--red)'];

function chartEmpty(message) {
    return '<div class="chart-empty">' + esc(message) + '</div>';
}

// Round to at most `places` decimals without trailing zeros ("2.50" -> "2.5").
function trim(value, places = 1) {
    if (value == null || !isFinite(value)) return '—';
    return String(Number(value.toFixed(places)));
}

function pct(rate) {
    // null means "no denominator", which is different from 0% — see _rate() in
    // the analytics router. Rendering both as "0%" hides a cold start.
    return rate == null ? '—' : (rate * 100).toFixed(1) + '%';
}

// ─── Horizontal bars ──────────────────────────────────────
// Used where labels are words rather than dates: funnels, term rankings.
// Horizontal because a vertical bar chart cannot fit a search term under it.
function hBarChart(rows, opts = {}) {
    if (!rows.length) return chartEmpty(opts.empty || 'No data yet');
    const max = Math.max(...rows.map(r => r.value), 1);
    const labelWidth = opts.labelWidth || 150;
    const rowHeight = 26;
    const height = rows.length * rowHeight + 8;
    const width = 520;
    const barArea = width - labelWidth - 60;

    const bars = rows.map((row, i) => {
        const y = i * rowHeight + 4;
        const w = Math.max((row.value / max) * barArea, row.value > 0 ? 2 : 0);
        const colour = row.colour || CHART_COLOURS[0];
        const note = row.note ? `<title>${esc(row.note)}</title>` : '';
        return `<g>${note}`
            + `<text x="${labelWidth - 8}" y="${y + 14}" text-anchor="end" class="c-label">${esc(row.label)}</text>`
            + `<rect x="${labelWidth}" y="${y + 3}" width="${w}" height="15" rx="2" fill="${colour}"/>`
            + `<text x="${labelWidth + w + 6}" y="${y + 15}" class="c-value">${esc(String(row.display ?? row.value))}</text>`
            + `</g>`;
    }).join('');

    return `<svg viewBox="0 0 ${width} ${height}" class="chart" role="img" `
        + `aria-label="${esc(opts.title || 'bar chart')}">${bars}</svg>`;
}

// ─── Vertical bars, optionally grouped ────────────────────
// `series` is [{name, colour, values:[]}], `labels` the x-axis categories.
function barChart(labels, series, opts = {}) {
    if (!labels.length) return chartEmpty(opts.empty || 'No data yet');
    const width = 560, height = 220;
    const padL = 44, padR = 10, padT = 12, padB = 34;
    const plotW = width - padL - padR, plotH = height - padT - padB;

    const max = Math.max(1, ...series.flatMap(s => s.values));
    const groupW = plotW / labels.length;
    const barW = Math.min((groupW - 6) / series.length, 26);

    const bars = labels.map((label, i) => series.map((s, j) => {
        const value = s.values[i] || 0;
        const h = (value / max) * plotH;
        const x = padL + i * groupW + (groupW - barW * series.length) / 2 + j * barW;
        const y = padT + plotH - h;
        return `<rect x="${x}" y="${y}" width="${Math.max(barW - 2, 1)}" height="${h}" rx="1" `
            + `fill="${s.colour}"><title>${esc(label)} — ${esc(s.name)}: ${value}</title></rect>`;
    }).join('')).join('');

    return `<svg viewBox="0 0 ${width} ${height}" class="chart" role="img" `
        + `aria-label="${esc(opts.title || 'bar chart')}">`
        + axes(padL, padT, plotW, plotH, max)
        + bars
        + xLabels(labels, padL, padT + plotH, groupW)
        + `</svg>`
        + legend(series);
}

// ─── Line chart over runs ─────────────────────────────────
function lineChart(labels, series, opts = {}) {
    if (labels.length < 2) return chartEmpty(opts.empty || 'Needs at least two runs');
    const width = 560, height = 220;
    const padL = 44, padR = 10, padT = 12, padB = 34;
    const plotW = width - padL - padR, plotH = height - padT - padB;

    const raw = Math.max(1, ...series.flatMap(s => s.values.filter(v => v != null)));
    const max = opts.max ?? niceMax(raw, 4);
    const x = i => padL + (labels.length === 1 ? plotW / 2 : (i / (labels.length - 1)) * plotW);
    const y = v => padT + plotH - (v / max) * plotH;

    const lines = series.map(s => {
        // Gaps rather than interpolation where a value is missing: a run with
        // no evaluations is not the same as a run halfway between neighbours.
        let path = '', pen = false;
        s.values.forEach((v, i) => {
            if (v == null) { pen = false; return; }
            path += (pen ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1) + ' ';
            pen = true;
        });
        const dots = s.values.map((v, i) => v == null ? '' :
            `<circle cx="${x(i).toFixed(1)}" cy="${y(v).toFixed(1)}" r="2.5" fill="${s.colour}">`
            + `<title>${esc(labels[i])}: ${trim(v, 2)}</title></circle>`).join('');
        return `<path d="${path.trim()}" fill="none" stroke="${s.colour}" stroke-width="2" `
            + `stroke-linejoin="round"/>${dots}`;
    }).join('');

    // Only a handful of x labels, or 60 run timestamps overlap into a smear.
    //
    // Chosen right-to-left, and spaced in viewBox units rather than by index.
    // Right-to-left because the newest run is the one you actually read, so it
    // must always be labelled; dropping whichever neighbour is too close to it
    // is the correct trade. Doing it left-to-right and then force-adding the
    // last label is what produced two timestamps 41px apart, overlapping.
    const step = Math.ceil(labels.length / 6);
    const minGap = 78;
    const chosen = [];
    let nextX = Infinity;
    for (let i = labels.length - 1; i >= 0; i--) {
        if (i !== labels.length - 1 && i % step !== 0) continue;
        const at = x(i);
        if (nextX - at < minGap) continue;
        nextX = at;
        chosen.push(
            `<text x="${at.toFixed(1)}" y="${padT + plotH + 16}" `
            + `text-anchor="middle" class="c-axis">${esc(labels[i])}</text>`);
    }
    // Reversed back to left-to-right so the DOM order matches the visual order,
    // which is what a screen reader and any copied text will follow.
    const sparse = chosen.reverse().join('');

    return `<svg viewBox="0 0 ${width} ${height}" class="chart" role="img" `
        + `aria-label="${esc(opts.title || 'line chart')}">`
        + axes(padL, padT, plotW, plotH, max, opts.yFormat)
        + lines + sparse
        + `</svg>`
        + legend(series);
}

// ─── Shared pieces ────────────────────────────────────────

// Round a maximum up to a readable tick value: 1, 2, 2.5 or 5 times a power of
// ten. Without this the axis reads 0 / 135 / 269 / 404 / 538, which is precise,
// unreadable, and makes two charts impossible to compare at a glance.
function niceMax(value, ticks) {
    if (!(value > 0)) return 1;
    const rough = value / ticks;
    const magnitude = Math.pow(10, Math.floor(Math.log10(rough)));
    const step = [1, 2, 2.5, 5, 10].find(m => m * magnitude >= rough) * magnitude;
    return step * ticks;
}

function axes(padL, padT, plotW, plotH, max, yFormat) {
    const ticks = 4;
    let out = '';
    for (let i = 0; i <= ticks; i++) {
        const value = (max / ticks) * i;
        const y = padT + plotH - (i / ticks) * plotH;
        out += `<line x1="${padL}" y1="${y}" x2="${padL + plotW}" y2="${y}" class="c-grid"/>`
            + `<text x="${padL - 6}" y="${y + 3}" text-anchor="end" class="c-axis">`
            + esc(yFormat ? yFormat(value) : trim(value, max < 5 ? 1 : 0)) + `</text>`;
    }
    return out;
}

function xLabels(labels, padL, baseline, groupW) {
    return labels.map((l, i) =>
        `<text x="${padL + i * groupW + groupW / 2}" y="${baseline + 16}" `
        + `text-anchor="middle" class="c-axis">${esc(l)}</text>`).join('');
}

function legend(series) {
    if (series.length < 2) return '';
    return '<div class="chart-legend">' + series.map(s =>
        `<span><i style="background:${s.colour}"></i>${esc(s.name)}</span>`).join('') + '</div>';
}
