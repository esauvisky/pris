"use strict";

// The web chat's service worker: it takes a share to the installed app and shows notifications. The one request it
// handles is that share; it caches nothing else: every page,
// script and API answer comes from the server, so the versioned names of pages.py keep a browser off an old file.
self.addEventListener("install", () => self.skipWaiting());

// Android hands a share to the installed app as a form posted to /share (share_target in the manifest). It is kept
// here, never sent to the server, for the page at the same address, which asks where it goes. A newer share replaces it.
self.addEventListener("fetch", (event) => {
  if (event.request.method !== "POST" || new URL(event.request.url).pathname !== "/share") return;
  event.respondWith(keepShare(event.request));
});

async function keepShare(request) {
  const cache = await caches.open("pris-share");
  const headers = { "Content-Type": request.headers.get("Content-Type") };
  await cache.put("/share", new Response(await request.blob(), { headers }));
  return Response.redirect("/share", 303);
}

// A notification of pris.core.push: the conversation's title, what happened and where a tap leads.
self.addEventListener("push", (event) => {
  const { title, body, url } = event.data.json();
  event.waitUntil(self.registration.showNotification(title, { body, icon: "/assets/icons/icon-192.png", data: { url } }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow(event.notification.data.url));
});
