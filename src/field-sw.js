const cacheName = 'gaia-field-shell-v1';
const shellPath = '/field';

self.addEventListener('install', (event) => {
  event.waitUntil(caches.open(cacheName).then((cache) => cache.add(shellPath)));
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== 'GET' || request.mode !== 'navigate' ||
      url.origin !== self.location.origin || url.pathname !== shellPath) return;

  event.respondWith((async () => {
    const cache = await caches.open(cacheName);
    try {
      const response = await fetch(request);
      if (response.ok && !response.redirected &&
          response.headers.get('content-type')?.startsWith('text/html')) {
        await cache.put(shellPath, response.clone());
      }
      return response;
    } catch (error) {
      const offline = await cache.match(shellPath);
      if (offline) return offline;
      throw error;
    }
  })());
});
