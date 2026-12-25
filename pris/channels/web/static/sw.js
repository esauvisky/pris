"use strict";

// The installed app's service worker. The one request it handles is a share; it caches nothing else: every page,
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
