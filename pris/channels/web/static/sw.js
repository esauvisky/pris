"use strict";

// The installed app's service worker. It handles no request and keeps no cache: every page, script and API answer
// comes from the server, so the versioned names of pages.py keep a browser off an old file.
self.addEventListener("install", () => self.skipWaiting());
