// Listings panel: filters, cards, pagination.

// ─── LISTINGS ──────────────────────────────────────────
// id -> name, used by both the listings filter dropdown and the per-card badge
// so you can tell at a glance which hunt surfaced a listing.
let searchItemNames = {};
// id -> min_value_factor, so the factor badge can be coloured against the
// threshold that hunt actually cares about.
let searchItemFactors = {};

// Colour the value factor relative to the search item's own min_value_factor:
// green once it clears the bar, yellow when it's close, dim otherwise. With no
// threshold configured, fall back to generic 2x / 1.5x marks.
function factorBadgeClass(factor, searchItemId) {
    if (factor == null) return 'badge-dim';
    const threshold = searchItemFactors[searchItemId];
    if (!threshold) {
        return factor >= 2 ? 'badge-green' : factor >= 1.5 ? 'badge-yellow' : 'badge-dim';
    }
    if (factor >= threshold) return 'badge-green';
    if (factor >= threshold * 0.8) return 'badge-yellow';
    return 'badge-dim';
}

function factorTitle(factor, searchItemId) {
    const threshold = searchItemFactors[searchItemId];
    return threshold
        ? `Min factor for this search item: ${threshold}x`
        : 'No min value factor set for this search item';
}

async function loadSearchItemFilter() {
    try {
        const res = await fetch(API + '/api/search-items');
        const items = await res.json();
        searchItemNames = {};
        searchItemFactors = {};
        items.forEach(i => {
            searchItemNames[i.id] = i.name;
            searchItemFactors[i.id] = i.min_value_factor;
        });

        const sel = document.getElementById('filter-search-item');
        const current = sel.value;
        sel.innerHTML = '<option value="">All Search Items</option>'
            + items.map(i => '<option value="' + i.id + '">' + esc(i.name) + '</option>').join('');
        // Preserve the active selection across refreshes, unless the item is gone
        if (current && searchItemNames[current] !== undefined) sel.value = current;
    } catch(e) {}
}

async function loadListings(page = 1) {
    currentPage = page;
    const params = new URLSearchParams();
    const searchItem = document.getElementById('filter-search-item').value;
    const platform = document.getElementById('filter-platform').value;
    const passed = document.getElementById('filter-passed').value;
    const minP = document.getElementById('filter-min-price').value;
    const maxP = document.getElementById('filter-max-price').value;
    const maxDist = document.getElementById('filter-max-distance').value;
    const maxAuctionH = document.getElementById('filter-max-auction-hours').value;
    const sort = document.getElementById('filter-sort').value;
    const order = document.getElementById('filter-order').value;

    if (searchItem) params.set('search_item_id', searchItem);
    if (platform) params.set('platform', platform);
    if (passed) params.set('passed', passed);
    if (minP) params.set('min_price', minP);
    if (maxP) params.set('max_price', maxP);
    // Guard with !== '' so an explicit 0 (e.g. "ends in <0h") isn't silently dropped
    if (maxDist !== '') params.set('max_distance_km', maxDist);
    if (maxAuctionH !== '') params.set('max_auction_hours', maxAuctionH);
    params.set('sort', sort);
    params.set('order', order);
    params.set('page', page);
    params.set('per_page', 30);

    const res = await fetch(API + '/api/listings?' + params);
    const data = await res.json();

    const container = document.getElementById('listings-container');
    if (!data.listings || data.listings.length === 0) {
        container.innerHTML = '<div class="empty-state"><h3>No listings found</h3><p>Adjust filters or run a scrape.</p></div>';
        document.getElementById('listings-pagination').innerHTML = '';
        return;
    }

    container.innerHTML = data.listings.map(l => {
        const factorBadge = factorBadgeClass(l.value_factor, l.search_item_id);
        const passedBadge = l.passed_filters === true ? 'badge-green' : l.passed_filters === false ? 'badge-red' : 'badge-dim';
        const passedText = l.passed_filters === true ? 'Passed' : l.passed_filters === false ? 'Filtered' : 'Pending';
        // Relevance is independent of the thresholds, so a filtered listing can
        // still be the right product -- that distinction is what tells you
        // whether to fix your terms or loosen your thresholds.
        let relevanceBadge = '';
        if (l.is_relevant === true) {
            relevanceBadge = '<span class="badge badge-blue" title="'
                + esc(l.relevance_reason || 'Matches the hunted category')
                + '">Right product</span>';
        } else if (l.is_relevant === false) {
            relevanceBadge = '<span class="badge badge-dim" title="'
                + esc(l.relevance_reason || 'Not the hunted category')
                + '">Wrong product</span>';
        }
        const confidence = l.confidence != null ? Math.round(l.confidence * 100) + '%' : '-';
        const distance = l.distance_km != null ? l.distance_km + ' km' : '-';
        const profit = l.estimated_value != null ? l.estimated_value - l.price : null;
        const imgSrc = safeUrl(l.image_url);
        const thumb = imgSrc
            ? '<div class="listing-thumb"><img src="' + imgSrc + '" alt="' + esc(l.title)
              + '" loading="lazy" decoding="async"></div>'
            : '';
        const href = safeUrl(l.url);
        const itemName = l.search_item_id != null ? searchItemNames[l.search_item_id] : null;
        const itemBadge = itemName
            ? '<span class="badge badge-dim" title="Search item">' + esc(itemName) + '</span>'
            : '';

        // Age: prefer true listing publish time; fall back to when we first scraped it.
        const nowIso = new Date().toISOString();
        const ageSrc = l.listed_at || l.scraped_at;
        const ageHours = ageSrc ? hoursBetween(ageSrc, nowIso) : null;
        const ageLabel = l.listed_at ? 'Age' : 'Seen';

        // Auction end: only Ricardo auctions have this.
        let auctionItem = '';
        if (l.auction_end_at) {
            const hoursToEnd = hoursBetween(nowIso, l.auction_end_at);
            if (hoursToEnd != null) {
                if (hoursToEnd < 0) {
                    auctionItem = '<div class="meta-item"><div class="meta-label">Auction</div><div class="meta-value dim">ended</div></div>';
                } else {
                    const endBadge = hoursToEnd < 6 ? 'badge-red' : hoursToEnd < 24 ? 'badge-yellow' : 'badge-dim';
                    auctionItem = '<div class="meta-item"><div class="meta-label">Ends in</div><div class="meta-value"><span class="badge ' + endBadge + '">' + formatDuration(hoursToEnd) + '</span></div></div>';
                }
            }
        }

        // Build meta items in a consistent order
        const items = [];
        items.push('<div class="meta-item"><div class="meta-label">Price</div><div class="meta-value">' + l.price + ' CHF</div></div>');
        if (l.estimated_value != null) {
            items.push('<div class="meta-item"><div class="meta-label">Value</div><div class="meta-value">' + l.estimated_value + ' CHF</div></div>');
        }
        if (profit != null) {
            const profitClass = profit > 0 ? '' : 'dim';
            items.push('<div class="meta-item"><div class="meta-label">Profit</div><div class="meta-value ' + profitClass + '">' + profit + ' CHF</div></div>');
        }
        if (l.value_factor != null) {
            items.push('<div class="meta-item"><div class="meta-label">Factor</div><div class="meta-value">'
                + '<span class="badge ' + factorBadge + '" title="'
                + esc(factorTitle(l.value_factor, l.search_item_id)) + '">'
                + l.value_factor.toFixed(2) + 'x</span></div></div>');
        }
        items.push('<div class="meta-item"><div class="meta-label">Confidence</div><div class="meta-value">' + confidence + '</div></div>');
        items.push('<div class="meta-item"><div class="meta-label">Distance</div><div class="meta-value">' + distance + '</div></div>');
        if (ageHours != null) {
            items.push('<div class="meta-item"><div class="meta-label">' + ageLabel + '</div><div class="meta-value">' + formatDuration(ageHours) + '</div></div>');
        }
        if (auctionItem) items.push(auctionItem);
        if (l.location) {
            items.push('<div class="meta-item"><div class="meta-label">Location</div><div class="meta-value dim" title="' + esc(l.location) + '">' + esc(l.location) + '</div></div>');
        }

        return `<div class="card listing-card" onclick="this.classList.toggle('expanded')"
             title="Click for AI reasoning and filter details">
            ${thumb}
            <div class="listing-body">
                <div class="card-header">
                    <div style="flex:1;min-width:0">
                        <div class="card-title">${href
                            ? `<a href="${href}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">${esc(l.title)}</a>`
                            : esc(l.title)}</div>
                    </div>
                    <div style="display:flex;gap:6px;align-items:center;flex-shrink:0">
                        ${l.passed_filters === true ? '<button class="btn btn-sm btn-danger" onclick="event.stopPropagation();unpassListing(' + l.id + ')">Unpass</button>' : ''}
                        ${relevanceBadge}
                        ${itemBadge}
                        <span class="badge ${passedBadge}">${passedText}</span>
                        <span class="badge badge-blue">${l.platform}</span>
                    </div>
                </div>
                <div class="meta-grid">
                    ${items.join('')}
                </div>
                <div class="card-detail">
                    ${l.description ? '<p style="margin-bottom:8px">' + esc(l.description).substring(0, 500) + '</p>' : ''}
                    ${l.eval_reasoning ? '<p><strong>AI Reasoning:</strong> ' + esc(l.eval_reasoning) + '</p>' : ''}
                    ${l.components ? '<p style="margin-top:6px"><strong>Components:</strong> ' + JSON.stringify(l.components) + '</p>' : ''}
                    ${l.component_values ? '<p><strong>Component Values:</strong> ' + JSON.stringify(l.component_values) + '</p>' : ''}
                    ${l.filter_results ? '<p><strong>Filters:</strong> ' + JSON.stringify(l.filter_results) + '</p>' : ''}
                    <p style="margin-top:6px;font-size:12px;color:var(--text-dim)">
                        Scraped: ${l.scraped_at || '-'} | Seller: ${esc(l.seller_name || '-')} | PLZ: ${l.postcode || '-'}
                        ${l.notified ? ' | Notified: ' + (l.notified_at || 'yes') : ''}
                    </p>
                </div>
            </div>
            <div class="expand-hint" aria-hidden="true">&#9660;</div>
        </div>`;
    }).join('');

    const totalPages = Math.ceil(data.total / data.per_page);
    document.getElementById('listings-pagination').innerHTML = `
        <button class="btn btn-sm" ${page <= 1 ? 'disabled' : ''} onclick="loadListings(${page-1})">Prev</button>
        <span>Page ${page} of ${totalPages} (${data.total} total)</span>
        <button class="btn btn-sm" ${page >= totalPages ? 'disabled' : ''} onclick="loadListings(${page+1})">Next</button>
    `;
}

async function unpassListing(id) {
    try {
        await fetch(API + '/api/listings/' + id + '/unpass', { method: 'POST' });
        loadListings(currentPage);
        loadStats();
    } catch(e) {
        alert('Failed to unpass: ' + e);
    }
}
