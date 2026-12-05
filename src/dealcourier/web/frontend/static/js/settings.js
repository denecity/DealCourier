// Settings: what is global, or yours rather than a hunt's -- your places, your alert devices, the alert mailbox, the marketplaces, the AI backend and
// the rest of config.yaml. Everything a single hunt decides lives on it.
//
// No Save button: every control writes its own field, so what is on screen
// is what is in config.yaml. Secrets are write-only: saved when you leave
// the field, never shown again.

let modelList = { models: [] };

// Config keys that are model ids get a dropdown of what the provider offers.
const MODEL_KEYS = ['default_model', 'terms_model', 'search_item_model', 'vision_model'];

async function renderSettings() {
    const [notif, shops, schema, models, mail, places, sub] = await Promise.all(
        ['/notifications', '/shops', '/settings/schema', '/models', '/mail-alerts', '/places'].map(p => api(p))
            .concat([alertSubscription().catch(() => null)]));
    if (route.screen !== 'settings') return;
    modelList = models.error ? { models: [] } : models;
    document.getElementById('main').innerHTML = '<div class="page settings-col">'
        + '<h1 class="screen-title">Settings</h1>' + placesCard2(places)
        + alertsCard(notif, sub) + mailCard(mail) + shopsCard(shops)
        + (schema.groups || []).map(configCard).join('') + appearanceCard() + accessCard()
        + '<p id="settings-msg" class="muted" role="status" aria-live="polite">Changes save as you make them.</p></div>';
}

function settingsStatus(text, bad) {
    const el = document.getElementById('settings-msg');
    if (!el) return;
    el.textContent = text;
    el.className = bad ? 'diag bad' : 'muted';
}

async function saving(path, method, body, label) {
    settingsStatus('Saving…');
    const res = await api(path, method, body);
    settingsStatus(res.error ? 'Failed: ' + res.error : label || 'Saved.', !!res.error);
    return res;
}

function card(title, badge, inner) {
    return '<div class="card"><div class="row"><h3>' + title + '</h3>' + (badge ? '<span class="right">' + badge + '</span>' : '')
        + '</div>' + inner + '</div>';
}

function secretInput(id, saved, placeholder, onchange) {
    return '<input type="password" id="' + id + '" autocomplete="new-password" placeholder="'
        + (saved ? '•••••••• saved, type to replace' : esc(placeholder)) + '" onchange="' + onchange + '">';
}

function forget(input) {
    input.value = '';
    input.placeholder = '•••••••• saved, type to replace';
}

// Everyone signed in has full access; what is left is the Claude connector
// and leaving.
function accessCard() {
    return card('Access', '', '<div class="row">'
        + '<button class="btn sm" onclick="newMcpLink()">MCP link for Claude</button>'
        + '<a class="btn sm tertiary" href="/auth/logout">Sign out</a></div>');
}

// The token is only ever shown here, once: the server keeps its hash.
async function newMcpLink() {
    if (me.has_mcp_token && !confirm('Issue a new MCP link? The old one stops working.')) return;
    const res = await api('/me/mcp-token', 'POST');
    me.has_mcp_token = true;
    prompt('Your MCP connector URL. Add it as a custom connector in Claude; it is shown only once.', res.url);
}

function placesCard2(places) {
    const list = Array.isArray(places) ? places : [];
    return card('Places', '', '<p class="hint">Home is where distances are measured from; hunts measure travel '
        + 'times to the others. A place a hunt uses cannot be deleted.</p>'
        + list.map(p => '<div class="place-row"><b class="grow">' + esc(p.label) + '</b><span class="muted">'
            + num(p.lat, 4) + ', ' + num(p.lon, 4) + (p.country ? ' · ' + esc(p.country) : '') + '</span>'
            + (p.used || p.label === 'Home' ? '' : '<button class="btn sm danger" onclick="deletePlace(' + p.id
                + ')">Delete</button>') + '</div>').join('')
        + '<div class="place-row"><input type="text" id="place-label" placeholder="Name, e.g. Office">'
        + '<input type="text" class="grow" id="place-query" placeholder="Postcode or address">'
        + '<button class="btn sm" onclick="addPlace()">Add</button></div>');
}

async function addPlace() {
    const label = document.getElementById('place-label').value, query = document.getElementById('place-query').value;
    const res = await saving('/places', 'POST', { label, query }, 'Place added.');
    if (!res.error) renderSettings();
}

async function deletePlace(id) {
    const res = await saving('/places/' + id, 'DELETE', undefined, 'Place deleted.');
    if (!res.error) renderSettings();
}

// ─── Alerts and sources ────────────────────────────────────

let alertInfo = { devices: [] };   // the last /notifications, for the buttons below

// Your devices, and whether this one is among them (alerts.js does the push side).
function alertsCard(n, sub) {
    alertInfo = n.error ? { devices: [] } : n;
    const devices = alertInfo.devices, here = sub && devices.find(d => d.endpoint === sub.endpoint);
    const badge = devices.length ? '<span class="pill good">' + devices.length + ' device' + (devices.length > 1 ? 's' : '') + '</span>'
        : '<span class="pill warn">Off</span>';
    let device;
    if (here) {
        device = '<span class="grow">This device gets alerts.</span>'
            + '<button class="btn sm" onclick="removeDevice(' + here.id + ')">Turn off here</button>';
    } else if (!pushSupported) {
        device = '<span class="hint grow">' + (onIos() && !installedApp()
            ? 'On an iPhone, alerts only reach the Home Screen app: tap Share, then Add to Home Screen, '
              + 'open DealCourier from there and turn them on in its Settings.'
            : 'This browser cannot receive alerts.') + '</span>';
    } else if (Notification.permission === 'denied') {
        device = '<span class="hint grow">Notifications are blocked for this site. Allow them in the browser\'s '
            + 'settings, then turn alerts on here.</span>';
    } else {
        device = '<span class="grow">This device gets no alerts.</span>'
            + '<button class="btn sm primary" onclick="alertsOn()">Turn on here</button>';
    }
    const missed = alertInfo.passed_not_yet_notified;
    const followed = itemsCache.filter(h => (alertInfo.hunts || []).includes(h.id));
    return card('Alerts', badge, '<p class="hint">A hunt alerts you once you switch on <b>Alert me</b> in its '
        + 'Settings; every pass of it is then pushed to your devices. To get fewer, raise that hunt\'s bar.'
        + (!devices.length && missed ? ' ' + missed + ' passed with no device to tell.' : '') + '</p>'
        + '<p class="hint">' + (followed.length ? 'Alerting you: ' + followed.map(h => '<a href="#/hunt/' + h.id
            + '/settings">' + esc(h.name) + '</a>').join(', ') : 'No hunt alerts you yet.') + '</p>'
        + '<div class="row">' + device + '</div>'
        + devices.map(d => '<div class="place-row"><b class="grow">' + esc(d.label || 'A device')
            + (here && here.id === d.id ? ' <span class="pill">this one</span>' : '') + '</b><span class="muted">added '
            + esc(relativeTime(d.created_at)) + '</span><button class="btn sm danger" onclick="removeDevice(' + d.id
            + ')">Remove</button></div>').join('')
        + (devices.length ? '<div class="row"><button class="btn sm" onclick="sendTest()">Send test</button>'
            + '<span id="notif-msg" class="muted"></span></div>' : ''));
}

async function alertsOn() {
    settingsStatus('Turning alerts on…');
    const res = await enableAlerts(alertInfo.public_key);
    settingsStatus(res.error ? 'Failed: ' + res.error : 'Alerts are on for this device.', !!res.error);
    if (!res.error) renderSettings();
}

// This device: unsubscribed here too, or the browser would keep a
// subscription nobody sends to.
async function removeDevice(id) {
    const sub = await alertSubscription(), d = alertInfo.devices.find(x => x.id === id);
    const res = sub && d && d.endpoint === sub.endpoint ? await disableAlerts(id)
        : await api('/notifications/devices/' + id, 'DELETE');
    settingsStatus(res.error ? 'Failed: ' + res.error : 'Device removed.', !!res.error);
    renderSettings();
}

async function sendTest() {
    const msg = document.getElementById('notif-msg');
    msg.textContent = 'Sending…';
    const r = await api('/notifications/test', 'POST');
    msg.textContent = (r.ok ? '✓ ' : '✕ ') + (r.message || r.error);
}

// Some portals block scraping, so their saved-search emails are read from a
// mailbox instead. Read-only: nothing is deleted or marked read.
function mailCard(m) {
    const badge = !m.configured ? '<span class="pill">Not set up</span>'
        : m.last_error ? '<span class="pill bad">Error</span>' : '<span class="pill good">Active</span>';
    const r = m.last_result || {};
    const last = m.last_poll_at ? 'Last checked ' + esc(relativeTime(m.last_poll_at)) + (m.last_error ? ': '
        + esc(m.last_error) : ' · ' + (r.emails || 0) + ' emails, ' + (r.new || 0) + ' new') : '';
    return card('Listing alert emails', badge, '<p class="hint">Read every few minutes from this mailbox, for the '
        + 'portals that block scraping. Turn their sources on per hunt.</p><div class="fields">'
        + '<div class="field"><label for="set-mail-user">Mailbox</label><input type="text" id="set-mail-user"'
        + ' autocomplete="off" value="' + esc(m.user || '') + '" onchange="saving(\'/mail-alerts\', \'PUT\','
        + ' {user: this.value}, \'Mailbox saved.\')"></div>'
        + '<div class="field"><label for="set-mail-pw">App password</label>'
        + secretInput('set-mail-pw', m.configured, 'the mail provider\'s app password', 'saveMailPassword(this)') + '</div></div>'
        + '<div class="row"><button class="btn sm" onclick="mailAction(\'test\')">Test connection</button>'
        + '<button class="btn sm" onclick="mailAction(\'poll\')"' + (m.configured ? '' : ' disabled') + '>Check now</button>'
        + '<span id="mail-msg" class="muted">' + last + '</span></div>');
}

async function saveMailPassword(input) {
    if (!input.value.trim()) return;
    await saving('/mail-alerts', 'PUT', { password: input.value.trim() }, 'App password saved.');
    forget(input);
}

async function mailAction(action) {
    const msg = document.getElementById('mail-msg');
    msg.textContent = action === 'test' ? 'Connecting…' : 'Checking the mailbox…';
    const r = await api('/mail-alerts/' + action, 'POST');
    msg.textContent = r.error ? 'Failed: ' + r.error : action === 'test'
        ? 'Connected. Alert emails in 14 days: ' + Object.entries(r.alert_emails_last_14_days || {})
            .map(([k, v]) => k + ' ' + v).join(', ')
        : (r.emails || 0) + ' emails, ' + (r.new || 0) + ' new, ' + (r.price_updates || 0) + ' price updates.';
}

function shopsCard(shops) {
    return card('Marketplaces', '', '<p class="hint">Switch a source off for everyone. A hunt narrows this further.</p>'
        + Object.keys(shops).filter(k => k !== 'error').map(m => '<div class="row">'
            + switchHtml(shops[m], m, 'toggleShop(\'' + m + '\', this)') + '<span class="m-' + m + '">' + m + '</span></div>').join(''));
}

async function toggleShop(platform, button) {
    const current = await api('/shops');
    current[platform] = setToggle(button, !current[platform]);
    saving('/shops', 'PUT', current);
}

// ─── config.yaml ───────────────────────────────────────────

function configCard(group) {
    return card(esc(group.title), '', (group.blurb ? '<p class="hint">' + esc(group.blurb) + '</p>' : '')
        + '<div class="fields">' + group.fields.map(configField).join('') + '</div>');
}

function configChanged(key, type, el) {
    let v = el.value.trim();
    if (type === 'bool') v = el.classList.contains('on');
    else if (type === 'int' || type === 'float') {
        if (v === '') return;   // mid-edit, not a value yet
        v = type === 'int' ? parseInt(v, 10) : parseFloat(v);
        if (Number.isNaN(v)) return;
    } else if (type === 'secret') {
        if (!v) return;
        forget(el);
    }
    later('cfg:' + key, type === 'int' || type === 'float' ? 600 : 0,
          () => saving('/settings/config', 'PUT', { values: { [key]: v } }));
}

function configField(f) {
    const id = 'cfg-' + f.key, handler = 'configChanged(\'' + f.key + '\', \'' + f.type + '\', this)';
    let input;
    if (MODEL_KEYS.includes(f.key)) {
        // The configured value always appears, even when the provider's list
        // failed: otherwise saving would silently switch to another model.
        const options = modelList.models || [], known = options.some(m => m.id === f.value);
        input = '<select id="' + id + '" onchange="' + handler + '"><option value="">' + (f.key === 'vision_model' ? '— off —' : '— inherit —') + '</option>'
            + (!known && f.value ? '<option selected>' + esc(f.value) + '</option>' : '')
            + options.map(m => '<option value="' + esc(m.id) + '"' + (m.id === f.value ? ' selected' : '') + '>'
                + esc(m.id + (m.prompt != null ? '  ·  $' + (m.prompt * 1e6).toFixed(2) + ' / $'
                              + (m.completion * 1e6).toFixed(2) + ' per 1M' : '')) + '</option>').join('') + '</select>';
    } else if (f.type === 'bool') {
        input = switchHtml(f.value, f.label, 'setToggle(this, !this.classList.contains(\'on\'));' + handler);
    } else if (f.type === 'secret') {
        input = secretInput(id, f.value, '', handler);
    } else {
        // Both events: input debounces while typing, change catches the spinner.
        input = '<input id="' + id + '" type="' + (f.type === 'text' ? 'text' : 'number') + '"'
            + (f.type === 'float' ? ' step="0.01"' : f.type === 'int' ? ' step="1"' : '')
            + ' value="' + esc(f.value ?? '') + '" ' + (f.type === 'text' ? 'onchange' : 'oninput') + '="' + handler + '">';
    }
    return '<div class="field"><label for="' + id + '">' + esc(f.label)
        + (f.restart ? ' <span class="pill warn">restart</span>' : '') + '</label>' + input
        + (f.hint ? '<div class="hint">' + esc(f.hint) + '</div>' : '') + '</div>';
}

// ─── Appearance ────────────────────────────────────────────

function appearanceCard() {
    const current = document.documentElement.dataset.theme || 'dark';
    return card('Appearance', '', '<div class="row">' + [['dark', 'Ink'], ['light', 'Paper']].map(([v, l]) =>
        '<button class="chip' + (current === v ? ' on' : '') + '" onclick="setTheme(\'' + v + '\')">' + l + '</button>').join('')
        + '</div>');
}

// config.yaml is the source of truth across browsers; localStorage only
// paints the last-known theme before the first fetch (see index.html).
async function setTheme(theme, persist = true) {
    document.documentElement.dataset.theme = theme;
    remember('dc-theme', theme);
    if (!persist) return;
    await api('/theme', 'PUT', { theme });
    renderSettings();
}
