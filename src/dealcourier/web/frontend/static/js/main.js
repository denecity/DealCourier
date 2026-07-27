// Wiring and boot. Must load LAST -- the init calls at the
// bottom depend on every other script being defined.

// Tab switching
document.querySelectorAll('.tab').forEach(tab => {
    tab.addEventListener('click', () => {
        document.querySelectorAll('.tab').forEach(t => {
            t.classList.remove('active');
            t.setAttribute('aria-selected', 'false');
        });
        document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
        tab.classList.add('active');
        tab.setAttribute('aria-selected', 'true');
        document.getElementById('panel-' + tab.dataset.panel).classList.add('active');

        const panel = tab.dataset.panel;
        if (panel === 'listings') loadSearchItemFilter().then(() => loadListings(currentPage));
        else if (panel === 'analytics') loadAnalytics();
        else if (panel === 'search-config') loadSearchItems();
        else if (panel === 'prompts') loadPrompts();
        else if (panel === 'schedule') startSchedulePolling();
        else if (panel === 'settings') loadSettings();
        else if (panel === 'products') loadProducts();
        else if (panel === 'logs') startLogStream();

        // Live polling only while its tab is on screen -- a 30-minute scrape
        // would otherwise keep fetching status behind every other panel.
        if (panel !== 'schedule') stopSchedulePolling();
    });
});
// ─── STATS BAR ──────────────────────────────────────
async function loadStats() {
    try {
        const res = await fetch(API + '/api/listings/stats');
        const s = await res.json();
        document.getElementById('stats-bar').innerHTML = `
            Total: <span>${s.total}</span> |
            Evaluated: <span>${s.evaluated}</span> |
            Relevant: <span>${s.relevant ?? 0}</span> |
            Passed: <span>${s.passed}</span> |
            Notified: <span>${s.notified}</span>
        `;
    } catch(e) {}
}
// Init — populate the search-item filter first so the cards can badge their item
initThemePicker();
loadSearchItemFilter().then(loadListings);
loadStats();
setInterval(loadStats, 30000);
