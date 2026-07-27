// Products panel.

// ─── PRODUCTS ──────────────────────────────────────
let products = [];
let productSort = { key: 'last_updated', dir: 'desc' };

function renderProducts() {
    const container = document.getElementById('products-container');
    if (!products.length) {
        container.innerHTML = '<div class="empty-state"><h3>No products yet</h3>'
            + '<p>Products are discovered as listings are evaluated.</p></div>';
        return;
    }

    const rows = sortRows(products, productSort).map(p => {
        const trend = p.value_trend != null
            ? (p.value_trend > 0.1 ? '<span style="color:var(--green)">up</span>'
            : p.value_trend < -0.1 ? '<span style="color:var(--red)">down</span>'
            : '<span style="color:var(--text-dim)">stable</span>')
            : '-';
        const updated = parseUtc(p.last_updated);
        return '<tr><td><strong>' + esc(p.name) + '</strong></td>'
            + '<td>' + esc(p.category || '-') + '</td>'
            + '<td>' + p.estimated_value + ' CHF</td>'
            + '<td>' + trend + '</td>'
            + '<td>' + p.sample_count + '</td>'
            + '<td title="' + esc(updated ? updated.toLocaleString() : '') + '">'
            + esc(relativeTime(p.last_updated)) + '</td></tr>';
    }).join('');

    const cols = [
        ['name', 'Name'], ['category', 'Category'], ['estimated_value', 'Est. Value'],
        ['value_trend', 'Trend'], ['sample_count', 'Samples'], ['last_updated', 'Last Updated'],
    ];
    container.innerHTML = '<div class="table-scroll"><table><thead><tr>'
        + cols.map(([key, label]) => sortableHeader(key, label, productSort, 'sortProducts')).join('')
        + '</tr></thead><tbody>' + rows + '</tbody></table></div>';
}

function sortProducts(key) {
    productSort = nextSort(productSort, key);
    renderProducts();
}

async function loadProducts() {
    const res = await fetch(API + '/api/products');
    const data = await res.json();
    products = data.products || [];
    renderProducts();
}
