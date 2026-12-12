const CACHE_NAME = 'your-app-cache-v4';  // Bump on every change to a cached file
const urlsToCache = [
  '/static/icons/avatar1.png',
  '/static/icons/avatar2.png',
  '/static/icons/avatar3.png',
  '/static/icons/avatar4.png',
  '/static/icons/avatar5.png',
  '/static/icons/avatar6.png',
  '/static/images/bg.jpg',
  '/static/icons/192.png',
  '/static/icons/512.png',
  '/manifest.json',
  // Built by tools/build_assets.py
  '/static/vendor/tailwind.min.css',
  '/static/vendor/fontawesome/css/all.min.css',
  '/static/vendor/fontawesome/webfonts/fa-solid-900.woff2',
  '/static/vendor/fontawesome/webfonts/fa-brands-400.woff2',
  '/static/vendor/Sortable.min.js'
];

// Pre-cache static assets on install
self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then(cache => cache.addAll(urlsToCache))
      .then(() => self.skipWaiting())  // take over at once instead of after every tab is closed
  );
});

// Drop the caches of earlier versions: caches.match() searches every cache, so an old
// copy of a file would otherwise still be served
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then(names => Promise.all(
      names.filter(name => name !== CACHE_NAME).map(name => caches.delete(name))
    )).then(() => self.clients.claim())
  );
});

// Serve cached static assets and allow dynamic or redirected requests
self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);

  // Only handle requests for static assets
  if (urlsToCache.some(asset => url.pathname === asset)) {
    event.respondWith(
      caches.match(event.request)
        .then(cached => cached || fetch(event.request))
    );
  } else {
    // All other requests (including dynamic or redirected ones) are handled by the browser
    event.respondWith(fetch(event.request));
  }
});