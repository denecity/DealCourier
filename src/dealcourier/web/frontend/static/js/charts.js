// Small charts drawn as SVG and HTML: stacked columns, horizontal bars, a
// heatmap and sparklines, all coloured from the theme tokens so a theme
// switch recolours them. One tooltip serves every chart.
//
// Marks follow one spec: columns at most 24px wide with a 4px rounded top and
// a 2px gap between stacked segments, hairline grid, numbers in text colours
// (the mark beside a label carries the series colour, never the text).
//
// Anything with a `data-tip` attribute shows it on hover: the first line is
// the title, every other "label\tvalue[\tcolour]" line a row.

// Marketplace identity hues (themes.css): the same platform is the same
// colour on every chart.
const PLATFORM_HUE = { tutti: 'mint', ricardo: 'peri', anibis: 'lilac', flatfox: 'sky', realadvisor: 'coral',
                       comparis: 'leaf', homegate: 'berry', immoscout24: 'amber', ebay: 'cobalt',
                       kleinanzeigen: 'sand', immostreet: 'emerald', immobilier: 'salmon' };

function platformColor(name) { return 'var(--' + (PLATFORM_HUE[name] || 'dim') + ')'; }

// Charts redraw at their container's width; a re-rendered page drops the old ones.
let chartObservers = [];
function dropCharts() {
    chartObservers.forEach(o => o.disconnect());
    chartObservers = [];
    hideTip();
}

function onWidth(el, draw) {
    let last = 0;
    const redraw = () => {
        const w = Math.floor(el.clientWidth);
        if (w && w !== last) draw((last = w));
    };
    redraw();   // now, not at the next frame: a background tab may not paint for a while
    const o = new ResizeObserver(redraw);
    o.observe(el);
    chartObservers.push(o);
}

// ─── Tooltip ───────────────────────────────────────────────

function tipEl() {
    let el = document.getElementById('chart-tip');
    if (!el) {
        el = document.createElement('div');
        el.id = 'chart-tip';
        el.className = 'chart-tip';
        el.hidden = true;
        document.body.appendChild(el);
    }
    return el;
}

// Labels come from listings and search terms: textContent only.
function showTip(text, x, y) {
    const el = tipEl();
    el.replaceChildren();
    const [title, ...lines] = String(text).split('\n');
    const head = document.createElement('div');
    head.className = 'tt-head';
    head.textContent = title;
    el.appendChild(head);
    for (const line of lines) {
        const [label, value, color] = line.split('\t');
        const row = document.createElement('div');
        row.className = 'tt-row';
        if (color) {
            const key = document.createElement('i');
            key.style.background = color;
            row.appendChild(key);
        }
        const v = document.createElement('b');
        v.textContent = value ?? '';
        const l = document.createElement('span');
        l.textContent = label;
        row.append(v, l);
        el.appendChild(row);
    }
    el.hidden = false;
    const r = el.getBoundingClientRect();
    const left = x + 14 + r.width > window.innerWidth - 8 ? x - 14 - r.width : x + 14;
    el.style.left = Math.max(8, left) + 'px';
    el.style.top = Math.max(8, Math.min(y - 10, window.innerHeight - r.height - 8)) + 'px';
}

function hideTip() {
    const el = document.getElementById('chart-tip');
    if (el) el.hidden = true;
}

function tipLine(label, value, color) { return '\n' + label + '\t' + value + (color ? '\t' + color : ''); }

// Hover and keyboard focus on every [data-tip] inside `root`.
function bindTips(root) {
    root.querySelectorAll('[data-tip]').forEach(el => {
        el.addEventListener('pointermove', e => showTip(el.dataset.tip, e.clientX, e.clientY));
        el.addEventListener('pointerleave', hideTip);
        el.addEventListener('focus', () => {
            const r = el.getBoundingClientRect();
            showTip(el.dataset.tip, r.right, r.top);
        });
        el.addEventListener('blur', hideTip);
    });
}

// ─── Scales ────────────────────────────────────────────────

function niceStep(max, ticks) {
    const raw = Math.max(max, 1) / (ticks || 4);
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const n = raw / mag;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10) * mag;
}

function compact(v) {
    return new Intl.NumberFormat(LOCALE, { notation: 'compact', maximumFractionDigits: 1 }).format(v);
}

// A rect with only its top corners rounded: columns grow from the baseline.
function topRounded(x, y, w, h, r) {
    r = Math.min(r, w / 2, h);
    return 'M' + x + ',' + (y + h) + 'V' + (y + r) + 'Q' + x + ',' + y + ' ' + (x + r) + ',' + y
        + 'H' + (x + w - r) + 'Q' + (x + w) + ',' + y + ' ' + (x + w) + ',' + (y + r) + 'V' + (y + h) + 'Z';
}

// ─── Stacked columns ───────────────────────────────────────
// o: { labels, titles?, series: [{ label, color, values }], height?, format?,
//      marker?: { at (column position, fractional), label }, ticksEvery?, totalLabel? }

function columnChart(el, o) {
    const fmt = o.format || (v => num(v, 0));
    onWidth(el, W => {
        const H = o.height || 190, left = 34, right = 6, top = 10, bottom = 22;
        const n = o.labels.length, pw = W - left - right, ph = H - top - bottom;
        const totals = o.labels.map((_, i) => o.series.reduce((s, x) => s + (x.values[i] || 0), 0));
        const step = niceStep(Math.max(...totals, 1), 4), max = Math.ceil(Math.max(...totals, 1) / step) * step;
        const band = pw / Math.max(n, 1), bw = Math.max(2, Math.min(24, band * 0.72));
        const y = v => top + ph - v / max * ph;
        let svg = '<svg class="chart" width="' + W + '" height="' + H + '" role="img"'
            + ' aria-label="' + esc(o.aria || '') + '">';
        for (let v = 0; v <= max + 1e-9; v += step) {
            svg += '<line class="grid" x1="' + left + '" x2="' + (W - right) + '" y1="' + y(v) + '" y2="' + y(v) + '"/>'
                + '<text class="tick" x="' + (left - 6) + '" y="' + (y(v) + 3.5) + '" text-anchor="end">'
                + esc(compact(v)) + '</text>';
        }
        const every = o.ticksEvery || Math.max(1, Math.ceil(n / Math.max(2, Math.floor(pw / 46))));
        o.labels.forEach((label, i) => {
            const cx = left + band * i + band / 2;
            svg += '<rect class="hover-band" data-i="' + i + '" x="' + (left + band * i) + '" y="' + top
                + '" width="' + band + '" height="' + ph + '"/>';
            let base = 0;
            const visible = o.series.filter(s => s.values[i] > 0);
            visible.forEach((s, k) => {
                const v = s.values[i], y0 = y(base), y1 = y(base + v);
                const gap = k ? 2 : 0, h = Math.max(1, y0 - y1 - gap);
                svg += k === visible.length - 1
                    ? '<path d="' + topRounded(cx - bw / 2, y0 - gap - h, bw, h, 4) + '" fill="' + s.color + '"/>'
                    : '<rect x="' + (cx - bw / 2) + '" y="' + (y0 - gap - h) + '" width="' + bw + '" height="' + h
                      + '" fill="' + s.color + '"/>';
                base += v;
            });
            if (i % every === 0)
                svg += '<text class="tick" x="' + cx + '" y="' + (H - 6) + '" text-anchor="middle">' + esc(label) + '</text>';
        });
        if (o.marker && o.marker.at != null) {
            const mx = left + band * o.marker.at;
            svg += '<line class="marker" x1="' + mx + '" x2="' + mx + '" y1="' + (top - 4) + '" y2="' + (top + ph) + '"/>'
                + '<text class="tick strong" x="' + (mx + 4) + '" y="' + (top + 6) + '">' + esc(o.marker.label) + '</text>';
        }
        svg += '<line class="axis" x1="' + left + '" x2="' + (W - right) + '" y1="' + (top + ph) + '" y2="' + (top + ph) + '"/></svg>';
        el.innerHTML = svg;
        const svgEl = el.firstChild;
        svgEl.addEventListener('pointermove', e => {
            const r = svgEl.getBoundingClientRect(), i = Math.floor((e.clientX - r.left - left) / band);
            if (i < 0 || i >= n) return hideTip(), mark(-1);
            mark(i);
            let text = (o.titles || o.labels)[i];
            if (o.series.length > 1) text += tipLine(o.totalLabel || 'Total', fmt(totals[i]));
            [...o.series].reverse().forEach(s => (text += tipLine(s.label, fmt(s.values[i] || 0), s.color)));
            if (o.extra) text += o.extra(i);
            showTip(text, e.clientX, e.clientY);
        });
        svgEl.addEventListener('pointerleave', () => (hideTip(), mark(-1)));
        function mark(i) {
            svgEl.querySelectorAll('.hover-band').forEach(b => b.classList.toggle('on', +b.dataset.i === i));
        }
    });
}

// ─── Horizontal bars (HTML) ────────────────────────────────
// rows: [{ label, sub?, value, color?, text?, tip? }]; one row per bar.

function hbarChart(rows, opts) {
    const o = opts || {}, max = Math.max(1, ...rows.map(r => r.value));
    return '<div class="hbars">' + rows.map(r => '<div class="hb" tabindex="0" data-tip="' + esc(r.tip || r.label
            + tipLine(o.unit || 'Count', num(r.value, 0))) + '">'
        + '<div class="hb-label"><span>' + esc(r.label) + '</span>'
        + (r.sub ? '<small>' + esc(r.sub) + '</small>' : '') + '</div>'
        + '<div class="hb-track"><i style="width:' + (100 * r.value / max).toFixed(2) + '%;background:'
        + (r.color || 'var(--peri)') + '"></i></div>'
        + '<b class="hb-v">' + esc(r.text ?? num(r.value, 0)) + '</b></div>').join('') + '</div>';
}

// ─── Heatmap (HTML grid) ───────────────────────────────────
// One hue, light to dark: more is stronger, none is the well. A square-root
// scale, so one burst (a backfill) does not flatten every other hour.

function heatmap(matrix, rowLabels, colLabels, tip) {
    const max = Math.max(1, ...matrix.flat());
    return '<div class="heat" style="grid-template-columns:34px repeat(' + colLabels.length + ',1fr)">'
        + matrix.map((row, r) => '<span class="heat-l">' + esc(rowLabels[r]) + '</span>' + row.map((v, c) =>
            '<i data-tip="' + esc(tip(r, c, v)) + '" style="' + (v ? 'background:rgba(var(--peri-rgb),'
                + (0.12 + 0.88 * Math.sqrt(v / max)).toFixed(3) + ')' : '') + '"></i>').join('')).join('')
        + '<span></span>' + colLabels.map(l => '<span class="heat-c">' + esc(l) + '</span>').join('') + '</div>';
}

// ─── Sparklines ────────────────────────────────────────────

function sparkline(values, color) {
    const n = values.length, max = Math.max(1, ...values), W = 100, H = 28;
    if (n < 2) return '';
    const pts = values.map((v, i) => [i / (n - 1) * W, H - 3 - v / max * (H - 6)]);
    const line = pts.map(p => p[0].toFixed(1) + ',' + p[1].toFixed(1)).join(' ');
    return '<svg class="spark" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none" aria-hidden="true">'
        + '<polygon points="0,' + H + ' ' + line + ' ' + W + ',' + H + '" fill="' + color + '" opacity=".1"/>'
        + '<polyline points="' + line + '" fill="none" stroke="' + color + '" stroke-width="2"'
        + ' vector-effect="non-scaling-stroke" stroke-linejoin="round" stroke-linecap="round"/></svg>';
}

// Two series as mini columns: all matches behind, passes in front.
function miniColumns(pairs, labels) {
    const max = Math.max(1, ...pairs.map(p => p[0]));
    return '<div class="minicols">' + pairs.map(([m, p], i) => '<span data-tip="' + esc(labels[i]
            + tipLine('Matched', m, 'var(--edge-2)') + tipLine('Passed', p, 'var(--mint)')) + '">'
        + '<i class="m" style="height:' + (m ? Math.max(8, 100 * m / max) : 0) + '%"></i>'
        + '<i class="p" style="height:' + (p ? Math.max(8, 100 * p / max) : 0) + '%"></i></span>').join('') + '</div>';
}

function legendHtml(series, hidden, handler) {
    return '<div class="legend">' + series.map(s => '<button class="lg' + (hidden.includes(s.key) ? ' off' : '') + '"'
        + ' aria-pressed="' + !hidden.includes(s.key) + '" onclick="' + handler + '(' + esc(JSON.stringify(s.key)) + ')">'
        + '<i style="background:' + s.color + '"></i>' + esc(s.label) + '</button>').join('') + '</div>';
}
