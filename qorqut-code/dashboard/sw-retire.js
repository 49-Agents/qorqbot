'use strict';

// Served as sw.js to switch the browser copy off: it removes the shell caches and itself.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil((async () => {
  const names = await caches.keys();
  await Promise.all(names.filter(name => name.startsWith('qorqbot-shell-')).map(name => caches.delete(name)));
  await self.registration.unregister();
  for (const client of await self.clients.matchAll({type: 'window'})) {
    try { await client.navigate(client.url); } catch {}
  }
})()));
self.addEventListener('fetch', () => {});
