// Search Config panel: CRUD plus the AI generator.

// ─── SEARCH ITEMS ──────────────────────────────────────
async function loadSearchItems() {
    const res = await fetch(API + '/api/search-items');
    const items = await res.json();
    const container = document.getElementById('search-items-container');

    if (!items.length) {
        container.innerHTML = '<div class="empty-state"><h3>No search items</h3><p>Create one to start finding deals.</p></div>';
        return;
    }

    container.innerHTML = items.map(item => {
        const toggleCls = item.enabled ? 'on' : '';
        const priceRow = item.min_price != null
            ? '<div class="meta-row">Price: <strong>' + item.min_price + '-' + (item.max_price || '...') + ' CHF</strong></div>' : '';
        const factorRow = item.min_value_factor != null
            ? '<div class="meta-row">Min Factor: <strong>' + item.min_value_factor + 'x</strong></div>' : '';
        const filterRow = item.custom_filters
            ? '<div class="meta-row">Filters: <strong>' + item.custom_filters.length + '</strong></div>' : '';
        return '<div class="card">'
            + '<div class="card-header">'
            + '<div class="card-title">' + esc(item.name) + '</div>'
            + '<div style="display:flex;gap:6px;align-items:center">'
            + '<button class="toggle ' + toggleCls + '" role="switch" aria-checked="'
            + (item.enabled ? 'true' : 'false') + '" aria-label="Enable ' + esc(item.name)
            + '" onclick="toggleSearchItem(' + item.id + ', ' + !item.enabled + ')"></button>'
            + '<button class="btn btn-sm" onclick="editSearchItem(' + item.id + ')">Edit</button>'
            + '<button class="btn btn-sm" onclick="regenTerms(' + item.id + ')">Regen Terms</button>'
            + '<button class="btn btn-sm btn-danger" onclick="deleteSearchItem(' + item.id + ')">Delete</button>'
            + '</div></div>'
            + '<div class="meta">'
            + '<div class="meta-row">Platforms: <strong>' + (item.platforms||[]).join(', ') + '</strong></div>'
            + '<div class="meta-row">Terms: <strong>' + (item.cached_search_terms||[]).length + '</strong> in pool '
            + '<button class="btn btn-sm" aria-expanded="false" onclick="toggleTermStats(' + item.id + ', this)">Effectiveness</button>'
            + '</div>'
            + '<div class="term-stats" id="term-stats-' + item.id + '" hidden></div>'
            + priceRow + factorRow + filterRow
            + '</div></div>';
    }).join('');
}

// ─── TERM EFFECTIVENESS ──────────────────────────────────────
// The sampler quietly stops querying terms it has measured as unproductive.
// This panel is the only way to see why a term went missing.
async function toggleTermStats(id, button) {
    const panel = document.getElementById('term-stats-' + id);
    if (!panel) return;

    if (!panel.hidden) {
        panel.hidden = true;
        button.setAttribute('aria-expanded', 'false');
        return;
    }

    panel.hidden = false;
    button.setAttribute('aria-expanded', 'true');
    panel.innerHTML = '<div class="muted">Loading...</div>';

    const res = await fetch(API + '/api/search-items/' + id + '/terms');
    const data = await res.json();
    if (data.error) {
        panel.innerHTML = '<div class="muted">' + esc(data.error) + '</div>';
        return;
    }

    const platforms = Object.keys(data.platforms || {}).sort();
    if (!platforms.length) {
        panel.innerHTML = '<div class="muted">No runs recorded yet. '
            + 'Every term is treated as untested and will be queried.</div>';
        return;
    }

    panel.innerHTML = platforms.map(name => {
        const rows = data.platforms[name].map(t => {
            // An unproven term's score is the optimistic placeholder, not a
            // measurement -- showing it as a number would be a lie.
            const scoreCell = t.proven ? t.score.toFixed(2) : 'untested';
            const cost = t.seconds_per_query != null ? t.seconds_per_query + 's' : '-';
            return '<tr><td>' + esc(t.term) + '</td>'
                + '<td class="num">' + scoreCell + '</td>'
                + '<td class="num">' + t.relevant + '/' + t.evaluated + '</td>'
                + '<td class="num">' + t.commits + '</td>'
                + '<td class="num">' + t.observations + '</td>'
                + '<td class="num">' + cost + '</td></tr>';
        }).join('');
        return '<h4>' + esc(name) + '</h4>'
            + '<div class="table-scroll"><table class="term-table">'
            + '<thead><tr><th>Term</th><th class="num">Relevant/run</th>'
            + '<th class="num">Relevant/eval</th><th class="num">Found</th>'
            + '<th class="num">Runs</th><th class="num">Cost</th></tr></thead>'
            + '<tbody>' + rows + '</tbody></table></div>';
    }).join('')
    + (data.unqueried.length
        ? '<div class="muted">' + data.unqueried.length
          + ' term(s) in the pool not yet queried on any platform.</div>'
        : '');
}

function showSearchItemModal(id = null) {
    document.getElementById('si-edit-id').value = id || '';
    document.getElementById('search-item-modal-title').textContent = id ? 'Edit Search Item' : 'New Search Item';
    if (!id) {
        document.getElementById('si-name').value = '';
        document.getElementById('si-plat-tutti').checked = true;
        document.getElementById('si-plat-ricardo').checked = false;
        document.getElementById('si-plat-anibis').checked = false;
        document.getElementById('si-specific-prompt').value = '';
        document.getElementById('si-general-prompt').value = '';
        document.getElementById('si-specific-count').value = '50';
        document.getElementById('si-general-count').value = '50';
        document.getElementById('si-min-price').value = '';
        document.getElementById('si-max-price').value = '';
        document.getElementById('si-min-profit').value = '';
        document.getElementById('si-min-factor').value = '';
        document.getElementById('si-include-auctions').checked = true;
        document.getElementById('si-include-free').checked = false;
        document.getElementById('si-eval-hint').value = '';
        document.getElementById('si-knowledge-base').value = '';
        document.getElementById('si-filters').value = '';
    }
    openModal('search-item-modal');
}

async function editSearchItem(id) {
    const res = await fetch(API + '/api/search-items');
    const items = await res.json();
    const item = items.find(i => i.id === id);
    if (!item) return;

    showSearchItemModal(id);
    document.getElementById('si-name').value = item.name;
    document.getElementById('si-plat-tutti').checked = (item.platforms||[]).includes('tutti');
    document.getElementById('si-plat-ricardo').checked = (item.platforms||[]).includes('ricardo');
    document.getElementById('si-plat-anibis').checked = (item.platforms||[]).includes('anibis');
    document.getElementById('si-specific-prompt').value = item.search_terms_specific_prompt || '';
    document.getElementById('si-general-prompt').value = item.search_terms_general_prompt || '';
    document.getElementById('si-specific-count').value = item.search_terms_specific_count || 50;
    document.getElementById('si-general-count').value = item.search_terms_general_count || 50;
    document.getElementById('si-min-price').value = item.min_price ?? '';
    document.getElementById('si-max-price').value = item.max_price ?? '';
    document.getElementById('si-min-profit').value = item.min_profit ?? '';
    document.getElementById('si-min-factor').value = item.min_value_factor ?? '';
    document.getElementById('si-include-auctions').checked = item.include_auctions !== false;
    document.getElementById('si-include-free').checked = item.include_free === true;
    document.getElementById('si-eval-hint').value = item.eval_hint || '';
    document.getElementById('si-knowledge-base').value = item.knowledge_base || '';
    document.getElementById('si-filters').value = (item.custom_filters||[]).join('\n');
}

async function saveSearchItem() {
    const id = document.getElementById('si-edit-id').value;
    const platforms = [];
    if (document.getElementById('si-plat-tutti').checked) platforms.push('tutti');
    if (document.getElementById('si-plat-ricardo').checked) platforms.push('ricardo');
    if (document.getElementById('si-plat-anibis').checked) platforms.push('anibis');

    const filtersRaw = document.getElementById('si-filters').value.trim();
    const filters = filtersRaw ? filtersRaw.split('\n').filter(f => f.trim()) : null;

    const body = {
        name: document.getElementById('si-name').value,
        platforms,
        search_terms_specific_prompt: document.getElementById('si-specific-prompt').value || null,
        search_terms_general_prompt: document.getElementById('si-general-prompt').value || null,
        search_terms_specific_count: parseInt(document.getElementById('si-specific-count').value) || 50,
        search_terms_general_count: parseInt(document.getElementById('si-general-count').value) || 50,
        min_price: parseInt(document.getElementById('si-min-price').value) || null,
        max_price: parseInt(document.getElementById('si-max-price').value) || null,
        min_profit: parseInt(document.getElementById('si-min-profit').value) || null,
        min_value_factor: parseFloat(document.getElementById('si-min-factor').value) || null,
        include_auctions: document.getElementById('si-include-auctions').checked,
        include_free: document.getElementById('si-include-free').checked,
        eval_hint: document.getElementById('si-eval-hint').value || null,
        knowledge_base: document.getElementById('si-knowledge-base').value || null,
        custom_filters: filters,
    };

    const url = id ? API + '/api/search-items/' + id : API + '/api/search-items';
    const method = id ? 'PUT' : 'POST';
    await fetch(url, { method, headers: {'Content-Type':'application/json'}, body: JSON.stringify(body) });
    closeModal('search-item-modal');
    loadSearchItems();
    loadSearchItemFilter();  // pick up the new/renamed item in the listings filter
}

// ─── AI SEARCH ITEM GENERATOR ──────────────────────────
function showAiGenerateModal() {
    document.getElementById('ai-gen-status').textContent = '';
    openModal('ai-generate-modal');
}

async function runAiGenerate() {
    const prompt = document.getElementById('ai-gen-prompt').value.trim();
    const status = document.getElementById('ai-gen-status');
    const btn = document.getElementById('ai-gen-btn');

    if (!prompt) {
        status.textContent = 'Describe what you want to hunt for first.';
        return;
    }

    btn.disabled = true;
    btn.textContent = 'Generating...';
    // A minute of silence behind a static line reads as a hung UI.
    status.replaceChildren();
    const spinner = document.createElement('span');
    spinner.className = 'spinner';
    status.appendChild(spinner);
    status.appendChild(document.createTextNode(
        'Writing the config and knowledge base. This can take a minute.'));

    try {
        const res = await fetch(API + '/api/search-items/generate', {
            method: 'POST', headers: {'Content-Type':'application/json'},
            body: JSON.stringify({ prompt })
        });
        const data = await res.json();

        if (data.error || !data.draft) {
            status.replaceChildren(document.createTextNode(
                'Failed: ' + (data.error || 'no draft returned')));
        } else {
            applySearchItemDraft(data.draft);
            closeModal('ai-generate-modal');
        }
    } catch(e) {
        status.replaceChildren(document.createTextNode('Failed: ' + e));
    }

    btn.disabled = false;
    btn.textContent = 'Generate';
}

// Fill the search item form from a generated draft. The user reviews and edits
// before saving -- nothing is persisted until they hit Save.
function applySearchItemDraft(d) {
    const platforms = d.platforms || ['tutti'];
    document.getElementById('si-name').value = d.name || '';
    document.getElementById('si-plat-tutti').checked = platforms.includes('tutti');
    document.getElementById('si-plat-ricardo').checked = platforms.includes('ricardo');
    document.getElementById('si-plat-anibis').checked = platforms.includes('anibis');
    document.getElementById('si-specific-prompt').value = d.search_terms_specific_prompt || '';
    document.getElementById('si-general-prompt').value = d.search_terms_general_prompt || '';
    document.getElementById('si-specific-count').value = d.search_terms_specific_count ?? 50;
    document.getElementById('si-general-count').value = d.search_terms_general_count ?? 50;
    document.getElementById('si-min-price').value = d.min_price ?? '';
    document.getElementById('si-max-price').value = d.max_price ?? '';
    document.getElementById('si-min-profit').value = d.min_profit ?? '';
    document.getElementById('si-min-factor').value = d.min_value_factor ?? '';
    document.getElementById('si-include-auctions').checked = d.include_auctions !== false;
    document.getElementById('si-include-free').checked = d.include_free === true;
    document.getElementById('si-eval-hint').value = d.eval_hint || '';
    document.getElementById('si-knowledge-base').value = d.knowledge_base || '';
    document.getElementById('si-filters').value = (d.custom_filters || []).join('\n');
}

async function toggleSearchItem(id, enabled) {
    await fetch(API + '/api/search-items/' + id, {
        method: 'PUT', headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ enabled })
    });
    loadSearchItems();
}

async function deleteSearchItem(id) {
    if (!confirm('Delete this search item?')) return;
    await fetch(API + '/api/search-items/' + id, { method: 'DELETE' });
    loadSearchItems();
    loadSearchItemFilter();
}

async function regenTerms(id) {
    const btn = event.target;
    btn.textContent = 'Generating...';
    btn.disabled = true;
    const res = await fetch(API + '/api/search-items/' + id + '/regenerate-terms', { method: 'POST' });
    const data = await res.json();
    btn.textContent = 'Regen Terms';
    btn.disabled = false;
    alert('Generated ' + (data.count || 0) + ' terms');
    loadSearchItems();
}
