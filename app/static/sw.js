"use strict";

const CACHE_PREFIX = "terlocal-offline-";
const CACHE_NAME = CACHE_PREFIX + "v1";
const OFFLINE_PAGE = "/offline.html";

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE_NAME);
    await cache.add(new Request(OFFLINE_PAGE, { cache: "reload" }));
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    const staleCaches = names.filter((name) => name !== CACHE_NAME &&
      (name.startsWith(CACHE_PREFIX) || name.startsWith("terneo-offline-")));
    await Promise.all(staleCaches.map((name) => caches.delete(name)));
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET" || request.mode !== "navigate") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin || url.pathname !== "/") return;
  event.respondWith((async () => {
    let live;
    try {
      live = await fetch(request);
      if (![502, 503, 504].includes(live.status)) return live;
    } catch {
      // The local server cannot be reached.
    }
    return (await caches.match(OFFLINE_PAGE, { cacheName: CACHE_NAME })) ?? live ?? Response.error();
  })());
});
