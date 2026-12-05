// The alert worker: shows what notifications/push.py sends, and opens it.
//
// Nothing else. No fetch handler and no cache, so every page still comes
// from the server and an update can never be hidden behind a stale copy.

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

self.addEventListener('push', e => {
    let a;
    try {
        a = e.data ? e.data.json() : {};
    } catch (err) {
        a = { body: e.data.text() };
    }
    // Always show something: iOS revokes the subscription of a worker that
    // receives a push and shows nothing.
    e.waitUntil(self.registration.showNotification(a.title || 'DealCourier', {
        body: a.body || '',
        tag: a.tag,
        icon: '/static/icon-192.png',
        badge: '/static/badge-96.png',
        image: a.image || undefined,
        // Buttons and images only where the browser has them (not iOS).
        actions: a.source_url ? [{ action: 'source', title: 'Open on ' + (a.source || 'the site') }] : [],
        data: { url: a.url || '/', source_url: a.source_url },
    }));
});

self.addEventListener('notificationclick', e => {
    e.notification.close();
    const d = e.notification.data || {};
    if (e.action === 'source' && d.source_url) {
        e.waitUntil(self.clients.openWindow(d.source_url));
        return;
    }
    e.waitUntil((async () => {
        // The app already open: bring it forward and let it route there,
        // rather than loading it a second time.
        const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
        const app = open.find(c => new URL(c.url).origin === self.location.origin);
        if (app) {
            try {
                await app.focus();
                app.postMessage({ open: d.url });
                return;
            } catch (err) { /* not allowed to focus: open it instead */ }
        }
        await self.clients.openWindow(d.url);
    })());
});

// The browser replaced the subscription on its own (Firefox does; the others
// mostly leave it to the app, which re-sends its subscription on every open).
self.addEventListener('pushsubscriptionchange', e => {
    const key = e.oldSubscription && e.oldSubscription.options.applicationServerKey;
    if (!key) return;
    e.waitUntil(self.registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key })
        .then(sub => fetch('/api/notifications/devices', {
            method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(sub.toJSON()),
        })));
});
