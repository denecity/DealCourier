// Boot and the shared poll loop. Must load LAST -- everything below depends on
// every other module being defined.

// One poll drives the rail card, the Engine screen and the deal counts, so a
// running scrape is visible from wherever you happen to be standing.
const POLL_MS = 4000;

async function boot() {
    // Before the first go('deals'), so the queue is loaded once with the right
    // filters rather than loaded, reconciled and loaded again.
    await syncFilters();
    await refreshRail();
    // Hunt drafting outlives the page that started it, so pick up anything
    // still running before the first paint.
    await pollDraftJobs();
    await loadRuns();
    await pollEngine();
    go('deals');
    startLogStream();

    setInterval(pollEngine, POLL_MS);
    // Runs change far more slowly than status, so they get their own cadence
    // rather than riding along with a 4-second poll.
    setInterval(loadRuns, 30000);
}

// Reconcile the pre-paint theme guess with config.yaml, which is the real
// source of truth across browsers.
async function syncTheme() {
    try {
        const data = await (await fetch(API + '/api/theme')).json();
        if (data.theme) {
            document.documentElement.dataset.theme = data.theme;
            localStorage.setItem('dc-theme', data.theme);
        }
    } catch (e) { /* keep the cached guess */ }
}

// Live search on the queue, debounced -- every keystroke is a query.
let queueSearchTimer = null;
document.getElementById('deal-search').addEventListener('input', e => {
    filters.q = e.target.value.trim();
    saveFilters();
    clearTimeout(queueSearchTimer);
    queueSearchTimer = setTimeout(() => loadDeals(false), 250);
});

document.addEventListener('keydown', e => {
    if (e.key === 'Escape') closeModal();
});

function closeModal() {
    document.getElementById('backdrop').hidden = true;
}

syncTheme();
boot();
