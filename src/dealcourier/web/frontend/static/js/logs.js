// Logs panel: search plus the live SSE stream.

// ─── LOGS ──────────────────────────────────────

// Strip the shared "dealcourier." prefix so the interesting part of the
// logger name is visible without horizontal scrolling.
function shortLogger(name) {
    return (name || '').replace(/^dealcourier\./, '');
}

// Build one rendered line. Returns a DOM node so callers never have to choose
// between innerHTML (escaping required) and textContent (no highlighting).
function logLineNode(e) {
    const line = document.createElement('div');
    line.className = 'log-line ' + e.level;

    const parts = [
        ['log-time', e.timestamp],
        ['log-level', e.level.padEnd(7)],
    ];
    // Only worker threads are worth showing; MainThread is the common case.
    if (e.thread && e.thread !== 'MainThread') parts.push(['log-thread', e.thread]);
    parts.push(['log-name', shortLogger(e.logger)]);

    parts.forEach(([cls, text]) => {
        const span = document.createElement('span');
        span.className = cls;
        span.textContent = text;
        line.appendChild(span);
        line.appendChild(document.createTextNode(' '));
    });

    const msg = document.createElement('span');
    msg.className = 'log-msg';
    msg.textContent = e.message;
    line.appendChild(msg);
    return line;
}

async function loadLogs() {
    const level = document.getElementById('log-level-filter').value;
    const search = document.getElementById('log-search').value;
    const params = new URLSearchParams();
    if (level) params.set('level', level);
    if (search) params.set('search', search);
    params.set('per_page', 200);

    const res = await fetch(API + '/api/logs?' + params);
    const data = await res.json();
    const container = document.getElementById('log-container');

    container.replaceChildren(...data.entries.reverse().map(logLineNode));

    if (document.getElementById('log-autoscroll').classList.contains('on')) {
        container.scrollTop = container.scrollHeight;
    }
}

function startLogStream() {
    loadLogs();
    if (logEventSource) logEventSource.close();

    logEventSource = new EventSource(API + '/api/logs/stream');
    logEventSource.onmessage = (event) => {
        const entry = JSON.parse(event.data);
        const levelFilter = document.getElementById('log-level-filter').value;
        if (levelFilter && entry.level !== levelFilter) return;

        const container = document.getElementById('log-container');
        container.appendChild(logLineNode(entry));

        if (document.getElementById('log-autoscroll').classList.contains('on')) {
            container.scrollTop = container.scrollHeight;
        }
    };
    logEventSource.onerror = () => {
        // Auto-reconnect after 3s if stream drops
        logEventSource.close();
        setTimeout(startLogStream, 3000);
    };
}
