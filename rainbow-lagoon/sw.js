// Rainbow Lagoon offline cache. Bump VERSION whenever anything but audio changes.
const VERSION = 'rl-v11';
const AUDIO = 'rl-audio'; // voice clips are named by their content, so they survive updates
const CORE = ['./', './index.html', './manifest.webmanifest', './icon-192.png', './icon-512.png', './apple-touch-icon.png'];
self.addEventListener('install', e => {
  // cache:'reload' skips the browser's own saved copy, which can be out of date
  e.waitUntil(caches.open(VERSION).then(c => c.addAll(CORE.map(u => new Request(u, { cache:'reload' })))).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil((async () => {
    const old = (await caches.keys()).filter(k => k !== VERSION && k !== AUDIO && k.startsWith('rl-'));
    await Promise.all(old.map(k => caches.delete(k)));
    await self.clients.claim();
    // pages from v10 and earlier can't refresh themselves, so do it for them
    if (old.some(k => /^rl-v([1-9]|10)$/.test(k)))
      for (const c of await self.clients.matchAll({ type:'window' })) c.navigate(c.url).catch(() => {});
  })());
});
const keep = (name, req, r) => { const copy = r.clone(); caches.open(name).then(c => c.put(req, copy)); return r; };
self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.pathname.endsWith('/sw.js')) return; // "Check for updates" must see the real thing
  // The game page: always the newest when online, the saved copy when offline.
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req.url, { cache:'no-cache' }).then(r => r.ok ? keep(VERSION, './index.html', r) : r).catch(() => caches.match('./index.html')));
    return;
  }
  // Everything else (voice, pictures, icons, the rounded font): saved copy first, then network.
  if (url.origin === location.origin || /fonts\.(googleapis|gstatic)\.com$/.test(url.hostname)) {
    const audio = url.pathname.includes('/audio/');
    e.respondWith(caches.match(req).then(hit => hit || fetch(req, audio || url.origin !== location.origin ? {} : { cache:'no-cache' })
      .then(r => r.ok || r.type === 'opaque' ? keep(audio ? AUDIO : VERSION, req, r) : r)));
  }
});
