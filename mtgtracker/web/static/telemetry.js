// How long this page took to load, and which of our scripts failed: one small
// beacon each to /telemetry (web/telemetry.py, which accepts only these fields).
// Never a URL, page text or an error's message. Nothing here may break a page.
(() => {
  try {
    const page = document.currentScript.dataset.route;
    const send = (event) => {
      try { navigator.sendBeacon("/telemetry", JSON.stringify(event)); } catch { /* not worth an error */ }
    };

    const pageLoaded = () => {
      try {
        const nav = performance.getEntriesByType("navigation")[0];
        if (!nav) return;
        send({
          ev: "fe.page", route: page,
          load_ms: Math.round(nav.loadEventEnd), first_byte_ms: Math.round(nav.responseStart),
        });
      } catch { /* old browser */ }
    };
    // loadEventEnd is only set once the load event is over.
    addEventListener("load", () => setTimeout(pageLoaded, 0));

    // A script of ours by its file name. An inline script's file is the page's own URL, which can hold a
    // lobby code: "inline". Anything else (an extension, a file elsewhere): "other".
    const where = (file, line, column) => {
      let name = "other";
      try {
        const url = new URL(file);
        if (url.origin === location.origin) {
          const ours = /^\/(?:discord\/)?static\/([a-z][a-z0-9-]*\.js)$/.exec(url.pathname);
          if (ours) name = ours[1];
          else if (url.pathname === location.pathname) name = "inline";
        }
      } catch { /* no file: "other" */ }
      return `${name}:${line || 0}:${column || 0}`;
    };

    const sent = new Set(); // at most 3 different errors a page
    const failed = (error, at) => {
      const raw = error && typeof error.name === "string" ? error.name : "";
      const name = /^[A-Za-z][A-Za-z0-9]{0,39}$/.test(raw) ? raw : "Unknown";
      const key = `${name} ${at}`;
      if (sent.size >= 3 || sent.has(key)) return;
      sent.add(key);
      send({ ev: "fe.err", page, name, at });
    };
    addEventListener("error", (event) => {
      try { failed(event.error, where(event.filename, event.lineno, event.colno)); } catch { /* see above */ }
    });
    addEventListener("unhandledrejection", (event) => {
      try {
        // A rejection has no file of its own; the first place in its stack, if the browser gives one.
        const spot = /(https?:\/\/[^\s()@]+):(\d+):(\d+)/.exec(String(event.reason?.stack ?? ""));
        failed(event.reason, spot ? where(spot[1], spot[2], spot[3]) : "other:0:0");
      } catch { /* see above */ }
    });
  } catch { /* a page works the same without this */ }
})();
