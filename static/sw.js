const CACHE = "chores-v1";
const SHELL = ["/", "/static/index.html"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))));
  self.clients.claim();
});

self.addEventListener("fetch", e => {
  if (e.request.url.includes("/api/") || e.request.url.includes("/auth/")) return;
  e.respondWith(caches.match(e.request).then(c => c || fetch(e.request)));
});
