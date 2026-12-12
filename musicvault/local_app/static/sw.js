// MusicVault Local v0.2.0-alpha.1 Service Worker
// Caches ONLY the versioned static shell. NEVER caches /api/* private data.
const CACHE_PREFIX = "musicvault-local-shell-";
const SHELL_CACHE = "musicvault-local-shell-v0.2.0-alpha.1";
const SHELL_ASSETS = [
  "/",
  "/static/styles.css",
  "/static/app.js",
  "/static/manifest.webmanifest",
  "/static/icon.svg",
  "/static/vendor/chart.umd.min.js"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      // Only delete caches this app owns, and only obsolete versions of them.
      Promise.all(
        keys
          .filter((k) => k.indexOf(CACHE_PREFIX) === 0 && k !== SHELL_CACHE)
          .map((k) => caches.delete(k))
      )
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  // NEVER cache API data or non-GET requests.
  if (event.request.method !== "GET" || url.pathname.startsWith("/api/")) {
    return;
  }
  if (url.origin !== self.location.origin) {
    return;
  }
  // Network-first shell: a restarted server is picked up immediately, and the cached copy is used
  // only when the local server is not reachable. app.js then refuses a mismatched server build.
  event.respondWith(
    fetch(event.request)
      .then((response) => {
        if (response && response.ok && SHELL_ASSETS.indexOf(url.pathname) !== -1) {
          const copy = response.clone();
          caches.open(SHELL_CACHE).then((cache) => cache.put(event.request, copy)).catch(() => {});
        }
        return response;
      })
      .catch(() => caches.match(event.request).then((cached) => cached || Response.error()))
  );
});
