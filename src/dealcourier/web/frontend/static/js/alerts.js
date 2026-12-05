// Alerts on this device: web push (notifications/push.py, /sw.js).
//
// A device gets alerts once someone said yes on it, in Settings. On an
// iPhone that has to happen inside the Home Screen app: iOS offers push to a
// web page nowhere else. After that the app re-sends its subscription on
// every open, because browsers rotate them and a new server key orphans them.

const pushSupported = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;

let alertWorker = null;   // the /sw.js registration, once there is one

function installedApp() {
    return matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
}

// iPadOS asks for desktop pages, so it says Macintosh; the touch points give it away.
function onIos() {
    return /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
}

async function startAlertWorker() {
    if (!('serviceWorker' in navigator)) return null;
    try {
        alertWorker = await navigator.serviceWorker.register('/sw.js');
    } catch (e) {
        alertWorker = null;
    }
    return alertWorker;
}

// A tap on an alert while the app is open: go to the listing without a reload.
if ('serviceWorker' in navigator) {
    navigator.serviceWorker.addEventListener('message', e => {
        if (e.data && e.data.open) location.hash = new URL(e.data.open, location.href).hash;
    });
}

function keyBytes(b64) {
    const s = atob(b64.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - b64.length % 4) % 4));
    return Uint8Array.from(s, c => c.charCodeAt(0));
}

function madeWith(sub, key) {
    const k = sub.options && sub.options.applicationServerKey;
    if (!k) return true;   // the browser does not say: assume it is the current one
    const a = new Uint8Array(k), b = keyBytes(key);
    return a.length === b.length && a.every((x, i) => x === b[i]);
}

async function alertSubscription() {
    if (!pushSupported) return null;
    if (!alertWorker) await startAlertWorker();
    return alertWorker ? alertWorker.pushManager.getSubscription() : null;
}

async function subscribeAlerts(publicKey) {
    const sub = await alertWorker.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(publicKey) });
    return api('/notifications/devices', 'POST', sub.toJSON());
}

// On every open. Only renews a subscription that exists: one turned off here
// stays off, even though the browser still has the permission.
async function syncAlerts() {
    if (!pushSupported || Notification.permission !== 'granted') return;
    try {
        const sub = await alertSubscription();
        if (!sub) return;
        const n = await api('/notifications');
        if (n.error) return;
        if (madeWith(sub, n.public_key)) return api('/notifications/devices', 'POST', sub.toJSON());
        await sub.unsubscribe();
        await subscribeAlerts(n.public_key);
    } catch (e) { /* the Settings card offers to turn them on again */ }
}

// From a tap: Safari only asks for the permission inside one, so it is the
// first thing this does.
async function enableAlerts(publicKey) {
    const permission = await Notification.requestPermission();
    if (permission !== 'granted') return { error: 'Notifications are blocked for this site in the browser\'s settings.' };
    if (!alertWorker && !(await startAlertWorker())) return { error: 'The alert worker did not start.' };
    await navigator.serviceWorker.ready;
    try {
        return await subscribeAlerts(publicKey);
    } catch (e) {
        return { error: e.message };
    }
}

async function disableAlerts(deviceId) {
    const sub = await alertSubscription();
    if (sub) await sub.unsubscribe();
    return deviceId ? api('/notifications/devices/' + deviceId, 'DELETE') : {};
}
