/* Vorrat: Hintergrunddienst nur für Mitteilungen (keine Zwischenspeicherung) */
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (x) { d = { body: e.data && e.data.text() }; }
  e.waitUntil(self.registration.showNotification(d.title || 'Vorrat', {
    body: d.body || '', icon: 'icon.png', badge: 'icon.png', tag: 'vorrat-mhd',
    data: { url: d.url || './' }
  }));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = new URL((e.notification.data && e.notification.data.url) || './', self.registration.scope).href;
  e.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(list => {
    for (const c of list) { if ('focus' in c) { c.postMessage({ open: url.includes('#angebote') ? 'angebote' : 'mhd' }); return c.focus(); } }
    return self.clients.openWindow(url);
  }));
});
