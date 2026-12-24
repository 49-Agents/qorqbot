// To switch the browser copy off for everyone, replace sw.js with the content of sw-retire.js.
// A retiring worker removes the browser's copy of the dashboard instead of keeping it: it drops every shell cache,
// unregisters itself and reloads the open pages so they come from the server again. It handles no request itself.
'use strict';

self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    await Promise.all(names.filter(name => name.startsWith('qorqbot-shell-')).map(name => caches.delete(name)));
    await self.registration.unregister();
    for (const client of await self.clients.matchAll({type: 'window'})) {
      try { await client.navigate(client.url); } catch (_) { /* a page that cannot be reloaded is still uncontrolled */ }
    }
  })());
});

// No request is handled here: respondWith is never called, so every request is answered by the network as before.
self.addEventListener('fetch', () => {});