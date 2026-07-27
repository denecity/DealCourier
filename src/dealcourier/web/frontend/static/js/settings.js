// Settings tab: everything that configures the app rather than schedules it.
//
// The config form renders itself from /api/settings/schema, so adding a knob
// means touching CONFIG_GROUPS in the settings router and nothing here. Hand-
// writing the fields would guarantee the two drift, which is exactly how the
// search-item generator ended up silently not setting include_auctions.

let settingsSchema = null;

async function loadSettings() {
    await Promise.all([
        loadConfigForm(),
        loadNotificationSettings(),
        loadShopSettings(),
        loadItemWebhooks(),
    ]);
}

// ─── CONFIG FORM ──────────────────────────────────────

function configField(f) {
    const id = 'cfg-' + f.key;
    const restart = f.restart
        ? '<span class="pill-note">restart required</span>' : '';
    let input;

    if (f.type === 'bool') {
        input = '<button class="toggle' + (f.value ? ' on' : '') + '" id="' + id + '"'
            + ' role="switch" aria-checked="' + (f.value ? 'true' : 'false') + '"'
            + ' aria-label="' + esc(f.label) + '" onclick="toggleSwitch(this)"></button>';
    } else {
        const step = f.type === 'float' ? ' step="0.1"' : (f.type === 'int' ? ' step="1"' : '');
        const type = f.type === 'text' ? 'text' : 'number';
        input = '<input type="' + type + '"' + step + ' id="' + id + '"'
            + ' value="' + esc(f.value == null ? '' : String(f.value)) + '">';
    }

    return '<div class="form-group' + (f.type === 'bool' ? ' inline' : '') + '">'
        + '<label for="' + id + '">' + esc(f.label) + restart + '</label>'
        + input
        + (f.hint ? '<div class="field-hint">' + esc(f.hint) + '</div>' : '')
        + '</div>';
}

async function loadConfigForm() {
    const container = document.getElementById('config-groups');
    settingsSchema = await (await fetch(API + '/api/settings/schema')).json();

    container.innerHTML = settingsSchema.groups.map(g =>
        '<div class="card settings-card">'
        + '<h3>' + esc(g.title) + '</h3>'
        + (g.blurb ? '<p class="section-blurb">' + esc(g.blurb) + '</p>' : '')
        + '<div class="field-grid">' + g.fields.map(configField).join('') + '</div>'
        + '</div>').join('');
}

async function saveConfig() {
    const msg = document.getElementById('config-message');
    const values = {};

    for (const group of settingsSchema.groups) {
        for (const f of group.fields) {
            const el = document.getElementById('cfg-' + f.key);
            if (!el) continue;
            if (f.type === 'bool') {
                values[f.key] = el.classList.contains('on');
            } else if (f.type === 'int' || f.type === 'float') {
                if (el.value === '') continue;      // leave unset values alone
                const n = f.type === 'int' ? parseInt(el.value, 10) : parseFloat(el.value);
                if (Number.isNaN(n)) {
                    msg.className = 'msg-error';
                    msg.textContent = f.label + ' must be a number.';
                    return;
                }
                values[f.key] = n;
            } else {
                values[f.key] = el.value.trim();
            }
        }
    }

    msg.className = 'muted';
    msg.textContent = 'Saving…';
    const data = await (await fetch(API + '/api/settings/config', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ values })
    })).json();

    if (data.error) {
        msg.className = 'msg-error';
        msg.textContent = data.error;
        return;
    }
    msg.className = 'muted';
    msg.textContent = 'Saved ' + data.updated.length + ' setting(s) to config.yaml.';
    loadConfigForm();
}

// ─── SHOPS ──────────────────────────────────────

async function loadShopSettings() {
    const data = await (await fetch(API + '/api/shops')).json();
    const labels = { tutti: 'Tutti.ch', ricardo: 'Ricardo.ch', anibis: 'Anibis.ch' };
    document.getElementById('shop-toggles').innerHTML =
        Object.entries(labels).map(([key, label]) =>
            '<label class="toggle-row">'
            + '<button class="toggle' + (data[key] ? ' on' : '') + '" role="switch"'
            + ' aria-checked="' + (data[key] ? 'true' : 'false') + '"'
            + ' aria-label="' + label + '"'
            + ' onclick="toggleShop(\'' + key + '\', ' + !data[key] + ')"></button>'
            + label + '</label>').join('');
}

async function toggleShop(platform, enabled) {
    const current = await (await fetch(API + '/api/shops')).json();
    current[platform] = enabled;
    await fetch(API + '/api/shops', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(current)
    });
    loadShopSettings();
}

// ─── NOTIFICATIONS ──────────────────────────────────────

async function loadNotificationSettings() {
    const badge = document.getElementById('notif-status');
    try {
        const s = await (await fetch(API + '/api/notifications')).json();

        const toggle = document.getElementById('notif-enabled');
        toggle.classList.toggle('on', s.enabled);
        toggle.setAttribute('aria-checked', s.enabled ? 'true' : 'false');

        document.getElementById('notif-min-factor').value = s.min_value_factor || '';
        document.getElementById('notif-min-profit').value = s.min_profit || '';
        document.getElementById('notif-max-distance').value = s.max_distance_km || '';
        // Never populated from the server -- the webhook is write-only.
        document.getElementById('notif-webhook').value = '';
        document.getElementById('notif-webhook').placeholder = s.webhook_configured
            ? '•••••••• (saved — type a new URL to replace)'
            : 'https://discord.com/api/webhooks/…';

        // One badge that says exactly why nothing is arriving.
        let cls = 'badge-green', text = 'Active';
        if (!s.webhook_configured) { cls = 'badge-red'; text = 'No webhook'; }
        else if (!s.enabled) { cls = 'badge-yellow'; text = 'Disabled'; }
        else if (s.passed_not_yet_notified) {
            text = 'Active — ' + s.passed_not_yet_notified + ' passed listing(s) queued';
        }
        badge.className = 'badge ' + cls;
        badge.textContent = text;
    } catch (e) {
        badge.className = 'badge badge-red';
        badge.textContent = 'Unavailable';
    }
}

async function saveNotificationSettings() {
    const msg = document.getElementById('notif-message');
    const num = id => {
        const v = document.getElementById(id).value;
        return v === '' ? 0 : parseFloat(v);
    };
    const body = {
        enabled: document.getElementById('notif-enabled').classList.contains('on'),
        min_value_factor: num('notif-min-factor'),
        min_profit: Math.round(num('notif-min-profit')),
        max_distance_km: num('notif-max-distance'),
    };
    // Only send the webhook when the user actually typed one, so saving
    // other settings can't wipe a stored URL.
    const webhook = document.getElementById('notif-webhook').value.trim();
    if (webhook) body.webhook_url = webhook;

    msg.textContent = 'Saving…';
    try {
        const data = await (await fetch(API + '/api/notifications', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        })).json();
        msg.className = data.error ? 'msg-error' : 'muted';
        msg.textContent = data.error ? 'Failed: ' + data.error : 'Saved.';
    } catch (e) {
        msg.className = 'msg-error';
        msg.textContent = 'Failed: ' + e;
    }
    loadNotificationSettings();
}

async function testNotification() {
    const btn = document.getElementById('notif-test-btn');
    const msg = document.getElementById('notif-message');
    btn.disabled = true;
    btn.textContent = 'Sending…';
    msg.textContent = '';
    try {
        const data = await (await fetch(API + '/api/notifications/test',
                                        { method: 'POST' })).json();
        msg.className = data.ok ? 'muted' : 'msg-error';
        msg.textContent = (data.ok ? '✓ ' : '✗ ') + data.message;
    } catch (e) {
        msg.className = 'msg-error';
        msg.textContent = '✗ ' + e;
    }
    btn.disabled = false;
    btn.textContent = 'Send Test';
}

// ─── PER-SEARCH-ITEM WEBHOOKS ──────────────────────────────────────
// Each hunt can route its own alerts to its own channel; anything without an
// override falls back to the global webhook above.

async function loadItemWebhooks() {
    const container = document.getElementById('item-webhooks');
    const items = await (await fetch(API + '/api/search-items/webhooks')).json();

    if (!items.length) {
        container.innerHTML = '<p class="muted">No search items yet.</p>';
        return;
    }

    container.innerHTML = items.map(i =>
        '<div class="webhook-row">'
        + '<span class="wh-name">' + esc(i.name) + '</span>'
        + '<span class="badge ' + (i.has_override ? 'badge-green' : 'badge-dim') + '">'
        + (i.has_override ? 'own channel' : 'global') + '</span>'
        + '<input type="password" id="wh-' + i.id + '" autocomplete="off"'
        + ' aria-label="Webhook URL for ' + esc(i.name) + '"'
        + ' placeholder="' + (i.has_override
            ? '•••••••• (saved — type to replace)'
            : 'https://… (leave blank to use the global webhook)') + '">'
        + '<button class="btn btn-sm" onclick="saveItemWebhook(' + i.id + ')">Save</button>'
        + (i.has_override
            ? '<button class="btn btn-sm" onclick="clearItemWebhook(' + i.id + ')">Clear</button>'
            : '')
        + '</div>').join('')
        + '<div id="webhook-message" class="muted" role="status" aria-live="polite"></div>';
}

async function putItemWebhook(id, url) {
    const msg = document.getElementById('webhook-message');
    const data = await (await fetch(API + '/api/search-items/' + id + '/webhook', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ webhook_url: url })
    })).json();

    if (data.error) {
        msg.className = 'msg-error';
        msg.textContent = data.error;
        return;
    }
    msg.className = 'muted';
    msg.textContent = data.has_override
        ? 'Saved — this hunt now posts to its own channel.'
        : 'Cleared — this hunt uses the global webhook again.';
    loadItemWebhooks();
}

function saveItemWebhook(id) {
    const url = document.getElementById('wh-' + id).value.trim();
    if (!url) {
        document.getElementById('webhook-message').textContent =
            'Enter a URL, or use Clear to fall back to the global webhook.';
        return;
    }
    putItemWebhook(id, url);
}

function clearItemWebhook(id) {
    putItemWebhook(id, '');
}
