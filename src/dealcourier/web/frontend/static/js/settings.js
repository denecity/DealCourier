// Settings: global configuration only. One scrolling column, no subtabs —
// there isn't enough here to justify them.
//
// Everything that belongs to a single hunt (thresholds, term scoring, the
// notify channel) lives on that hunt, not here.

let configSchema = null;
let modelList = { models: [], from_provider: false };

// Which config keys are model ids. They get a dropdown of what the provider
// actually offers with its price, rather than a text box you have to know the
// exact string for.
const MODEL_KEYS = ['default_model', 'terms_model', 'search_item_model'];

async function renderSettings() {
    const el = document.getElementById('settings-root');
    const [notif, shops, schema, models, mail] = await Promise.all([
        (await fetch(API + '/api/notifications')).json(),
        (await fetch(API + '/api/shops')).json(),
        (await fetch(API + '/api/settings/schema')).json(),
        (await fetch(API + '/api/models')).json(),
        (await fetch(API + '/api/mail-alerts')).json(),
    ]);
    configSchema = schema;
    modelList = models;

    el.innerHTML =
        '<h1 class="screen-title" style="margin-bottom:16px">Settings</h1>'
        + notificationsCard(notif)
        + mailAlertsCard(mail)
        + marketplacesCard(shops)
        + schema.groups.map(configCard).join('')
        + appearanceCard()
        + '<div class="row" style="margin-top:16px">'
        + '<span id="settings-msg" class="muted" role="status" aria-live="polite">'
        + 'Changes save as you make them.</span>'
        + '</div>';
}

// ─── Saving ────────────────────────────────────────────────
// There is no Save button. Every control writes its own field, so what is on
// screen is what is in config.yaml -- a form that needed a separate Save could
// be left showing values that were never applied.

let settingsSaveTimers = {};

function settingsStatus(text, bad) {
    const msg = document.getElementById('settings-msg');
    if (!msg) return;
    msg.textContent = text;
    msg.className = bad ? 'diag bad' : 'muted';
}

// Typed-into fields debounce; a toggle or a dropdown writes at once. Each key
// keeps its own timer so editing two fields quickly cannot drop the first.
function saveConfigValue(key, value, debounceMs) {
    clearTimeout(settingsSaveTimers[key]);
    settingsSaveTimers[key] = setTimeout(async () => {
        settingsStatus('Saving…');
        try {
            const res = await (await fetch(API + '/api/settings/config', {
                method: 'PUT', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ values: { [key]: value } }),
            })).json();
            settingsStatus(res.error ? 'Failed: ' + res.error : 'Saved.', !!res.error);
        } catch (e) {
            settingsStatus('Failed: ' + e.message, true);
        }
    }, debounceMs || 0);
}

// Reads the live value off the control, so one handler serves every type.
function configChanged(key, type, el) {
    let value;
    if (type === 'bool') value = el.classList.contains('on');
    else if (type === 'int' || type === 'float') {
        if (el.value === '') return;             // mid-edit, not a value yet
        value = type === 'int' ? parseInt(el.value, 10) : parseFloat(el.value);
        if (Number.isNaN(value)) return;
    } else value = el.value.trim();

    saveConfigValue(key, value, type === 'bool' || type === 'text' ? 0 : 600);
}

async function saveNotifications(body, label) {
    settingsStatus('Saving…');
    try {
        const res = await (await fetch(API + '/api/notifications', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        })).json();
        settingsStatus(res.error ? 'Failed: ' + res.error : label, !!res.error);
    } catch (e) {
        settingsStatus('Failed: ' + e.message, true);
    }
}

function notificationsToggled(button) {
    toggleSwitch(button);
    saveNotifications({ enabled: button.classList.contains('on') }, 'Saved.');
}

// The webhook saves on blur, never per keystroke: a debounced save would store
// half-typed URLs, and this field overwrites a working credential.
function webhookCommitted(input) {
    const url = input.value.trim();
    if (!url) return;
    saveNotifications({ webhook_url: url }, 'Webhook saved.');
    input.value = '';
    input.placeholder = '•••••••• (saved — type to replace)';
}

function notificationsCard(n) {
    const badge = !n.webhook_configured ? '<span class="pill bad">No webhook</span>'
        : !n.enabled ? '<span class="pill warn">Disabled</span>'
        : '<span class="pill good">Active</span>';

    return '<div class="card"><div class="row"><h3>Notifications</h3>'
        + '<span style="margin-left:auto"></span>' + badge + '</div>'
        + '<p class="hint" style="margin-bottom:12px">Everything that passes a hunt '
        + 'is sent. To get fewer alerts, tighten that hunt — there are no extra '
        + 'gates here. Per-hunt channels live on each hunt.</p>'
        + '<div class="field"><label for="set-webhook">Default Discord webhook</label>'
        + '<input type="password" id="set-webhook" autocomplete="off" placeholder="'
        + (n.webhook_configured ? '•••••••• (saved — type to replace)'
                                : 'https://discord.com/api/webhooks/…') + '"'
        + ' onchange="webhookCommitted(this)">'
        + '<div class="hint">Saved when you leave the field. Stored in config.yaml '
        + 'and never shown again.</div>'
        + '</div>'
        + '<div class="row">'
        + '<button class="toggle' + (n.enabled ? ' on' : '') + '" id="set-notif-on"'
        + ' role="switch" aria-checked="' + n.enabled + '" aria-label="Enable notifications"'
        + ' onclick="notificationsToggled(this)"></button><span>Enabled</span>'
        + '<button class="btn sm" onclick="sendTest()">Send test</button>'
        + '<span id="notif-msg" class="muted"></span>'
        + '</div></div>';
}

function marketplacesCard(shops) {
    return '<div class="card"><h3>Marketplaces</h3>'
        + '<p class="hint" style="margin-bottom:10px">Globally enable or disable '
        + 'scrapers. A hunt can narrow this further in its own settings.</p>'
        + Object.keys(shops).map(m =>
            '<div class="row" style="margin-top:9px">'
            + '<button class="toggle dense' + (shops[m] ? ' on' : '') + '" role="switch"'
            + ' aria-checked="' + shops[m] + '" aria-label="' + m + '"'
            + ' onclick="toggleShop(\'' + m + '\', ' + !shops[m] + ')"></button>'
            + '<span class="' + (shops[m] ? 'm-' + m : 'muted') + '">' + m + '</span>'
            + '</div>').join('')
        + '</div>';
}

function configCard(group) {
    return '<div class="card"><h3>' + esc(group.title) + '</h3>'
        + (group.blurb ? '<p class="hint" style="margin-bottom:12px">'
            + esc(group.blurb) + '</p>' : '')
        + '<div class="fields">' + group.fields.map(configField).join('') + '</div></div>';
}

function priceLabel(m) {
    // Providers quote per token; per million is the only scale anyone reasons
    // about. Shown only when the provider actually reports pricing -- most
    // OpenAI-compatible backends do not.
    if (m.prompt == null && m.completion == null) return '';
    const perM = v => v == null ? '?' : '$' + (v * 1e6).toFixed(2);
    return '  ·  ' + perM(m.prompt) + ' in / ' + perM(m.completion) + ' out per 1M';
}

function modelField(f) {
    const id = 'cfg-' + f.key;
    const options = modelList.models || [];
    // The configured value always appears, even when the provider's list call
    // failed -- otherwise saving would silently switch you to another model.
    const known = options.some(m => m.id === f.value);
    return '<div class="field"><label for="' + id + '">' + esc(f.label) + '</label>'
        + '<select id="' + id + '" onchange="configChanged(\'' + f.key + '\', \'text\', this)">'
        + '<option value=""' + (f.value ? '' : ' selected') + '>— inherit —</option>'
        + (known ? '' : (f.value
            ? '<option value="' + esc(f.value) + '" selected>' + esc(f.value)
              + ' (not in the provider list)</option>' : ''))
        + options.map(m => '<option value="' + esc(m.id) + '"'
            + (m.id === f.value ? ' selected' : '') + '>'
            + esc(m.id + priceLabel(m)) + '</option>').join('')
        + '</select>'
        + (f.hint ? '<div class="hint">' + esc(f.hint) + '</div>' : '')
        + (modelList.from_provider ? '' :
            '<div class="hint">Could not read the provider\'s model list — '
            + 'check the API key and base URL.</div>')
        + '</div>';
}

function configField(f) {
    if (MODEL_KEYS.includes(f.key)) return modelField(f);
    const id = 'cfg-' + f.key;
    const restart = f.restart
        ? ' <span class="pill warn">restart required</span>' : '';
    const handler = 'configChanged(\'' + f.key + '\', \'' + f.type + '\', this)';
    const input = f.type === 'bool'
        ? '<button class="toggle' + (f.value ? ' on' : '') + '" id="' + id + '"'
          + ' role="switch" aria-checked="' + !!f.value + '" aria-label="' + esc(f.label) + '"'
          + ' onclick="toggleSwitch(this);' + handler + '"></button>'
        : '<input id="' + id + '" type="' + (f.type === 'text' ? 'text' : 'number') + '"'
          + (f.type === 'float' ? ' step="0.01"' : f.type === 'int' ? ' step="1"' : '')
          + ' value="' + esc(f.value == null ? '' : String(f.value)) + '"'
          // Both: input debounces while you type, change catches the spinner
          // arrows and a paste that never fires input.
          + ' oninput="' + handler + '" onchange="' + handler + '">';

    return '<div class="field"><label for="' + id + '">' + esc(f.label) + restart + '</label>'
        + input + (f.hint ? '<div class="hint">' + esc(f.hint) + '</div>' : '') + '</div>';
}

function appearanceCard() {
    const current = document.documentElement.dataset.theme || 'dark';
    return '<div class="card"><h3>Appearance</h3>'
        + '<div class="row" style="margin-top:8px">'
        + [['dark', 'Ink'], ['light', 'Paper']].map(([value, label]) =>
            '<button class="chip' + (current === value ? ' on' : '') + '"'
            + ' onclick="setTheme(\'' + value + '\')">' + label + '</button>').join('')
        + '</div></div>';
}

// ─── Actions ───────────────────────────────────────────────

async function setTheme(theme) {
    document.documentElement.dataset.theme = theme;
    try { localStorage.setItem('dc-theme', theme); } catch (e) {}
    await fetch(API + '/api/theme', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ theme }),
    });
    renderSettings();
}

async function toggleShop(platform, enabled) {
    const current = await (await fetch(API + '/api/shops')).json();
    current[platform] = enabled;
    await fetch(API + '/api/shops', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(current),
    });
    renderSettings();
}

async function sendTest() {
    const msg = document.getElementById('notif-msg');
    msg.textContent = 'Sending…';
    const data = await (await fetch(API + '/api/notifications/test',
                                    { method: 'POST' })).json();
    msg.textContent = (data.ok ? '✓ ' : '✕ ') + data.message;
    msg.className = data.ok ? 'muted' : 'diag bad';
}

// ─── Listing alert emails ──────────────────────────────────
// Homegate, ImmoScout24 and Comparis block scraping, so their saved-search emails are read
// from a mailbox instead. The app password is write-only like the webhook.

function mailAlertsCard(m) {
    const badge = !m.configured ? '<span class="pill">Not set up</span>'
        : m.last_error ? '<span class="pill bad">Error</span>'
        : '<span class="pill good">Active</span>';
    const r = m.last_result || {};
    const last = m.last_poll_at
        ? 'Last checked ' + esc(relativeTime(m.last_poll_at))
          + (m.last_error ? ': ' + esc(m.last_error)
             : ' · ' + (r.emails || 0) + ' email(s), ' + (r.new || 0) + ' new, '
               + (r.price_updates || 0) + ' price update(s), ' + (r.skipped || 0) + ' outside every hunt')
        : (m.configured ? 'Not checked yet.' : '');
    return '<div class="card" style="margin-top:14px"><div class="row"><h3>Listing alert emails</h3>'
        + '<span style="margin-left:auto"></span>' + badge + '</div>'
        + '<p class="hint" style="margin-bottom:12px">Homegate, ImmoScout24 and Comparis block scraping, so DealCourier '
        + 'reads their search-alert emails from a mailbox instead, every ' + m.poll_minutes + ' minutes. '
        + 'Read-only: nothing is deleted or marked read. Turn the sources on per hunt.</p>'
        + '<div class="fields">'
        + '<div class="field"><label for="set-mail-user">Mailbox</label>'
        + '<input type="text" id="set-mail-user" autocomplete="off" placeholder="flat.scrape@gmail.com"'
        + ' value="' + esc(m.user || '') + '" onchange="mailAlertsSave({user: this.value}, \'Mailbox saved.\')"></div>'
        + '<div class="field"><label for="set-mail-pw">App password</label>'
        + '<input type="password" id="set-mail-pw" autocomplete="new-password" placeholder="'
        + (m.configured ? '•••••••• (saved — type to replace)' : 'the 16-character Google app password') + '"'
        + ' onchange="mailPasswordCommitted(this)">'
        + '<div class="hint">Gmail: Google Account → Security → App passwords. Stored in config.yaml, '
        + 'never shown again.</div></div>'
        + '</div>'
        + '<div class="row">'
        + '<button class="btn sm" onclick="mailAlertsTest()">Test connection</button>'
        + '<button class="btn sm" onclick="mailAlertsPoll()"' + (m.configured ? '' : ' disabled') + '>Check now</button>'
        + '<span id="mail-msg" class="muted">' + last + '</span>'
        + '</div></div>';
}

async function mailAlertsSave(body, label) {
    settingsStatus('Saving…');
    try {
        const res = await (await fetch(API + '/api/mail-alerts', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        })).json();
        settingsStatus(res.error ? 'Failed: ' + res.error : label, !!res.error);
        return res;
    } catch (e) {
        settingsStatus('Failed: ' + e.message, true);
    }
}

// Saved on change, then cleared from the field, like the webhook.
async function mailPasswordCommitted(input) {
    const value = input.value.trim();
    if (!value) return;
    await mailAlertsSave({ password: value }, 'App password saved.');
    input.value = '';
    input.placeholder = '•••••••• (saved — type to replace)';
}

async function mailAlertsTest() {
    const msg = document.getElementById('mail-msg');
    msg.textContent = 'Connecting…';
    msg.className = 'muted';
    try {
        const r = await (await fetch(API + '/api/mail-alerts/test', { method: 'POST' })).json();
        if (r.ok) {
            const c = r.alert_emails_last_14_days || {};
            msg.textContent = 'Connected. Alert emails in the last 14 days: Comparis '
                + (c.comparis || 0) + ', Homegate ' + (c.homegate || 0) + ', ImmoScout24 ' + (c.immoscout24 || 0) + '.';
            msg.className = 'm-tutti';
        } else {
            msg.textContent = 'Failed: ' + r.error;
            msg.className = 'diag bad';
        }
    } catch (e) {
        msg.textContent = 'Failed: ' + e.message;
        msg.className = 'diag bad';
    }
}

async function mailAlertsPoll() {
    const msg = document.getElementById('mail-msg');
    msg.textContent = 'Checking the mailbox…';
    try {
        const r = await (await fetch(API + '/api/mail-alerts/poll', { method: 'POST' })).json();
        msg.textContent = (r.emails || 0) + ' email(s), ' + (r.listings || 0) + ' listing(s): '
            + (r.new || 0) + ' new, ' + (r.price_updates || 0) + ' price update(s), '
            + (r.skipped || 0) + ' outside every hunt.';
    } catch (e) {
        msg.textContent = 'Failed: ' + e.message;
    }
}
