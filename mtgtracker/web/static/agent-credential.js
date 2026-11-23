// The one-time agent credential page: Download (a file made here, in the
// browser -- the secret is never fetched again) and Copy. Without JS the
// textarea can still be selected and copied by hand.
(function () {
  "use strict";
  const text = document.getElementById("agent-env");
  if (!text) return;
  const download = document.querySelector("[data-agent-download]");
  if (download) {
    download.addEventListener("click", function () {
      const blob = new Blob([text.value], { type: "text/plain" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = download.getAttribute("data-agent-download") || "mtgtracker-agent.env";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    });
  }
  const copy = document.querySelector("[data-agent-copy]");
  if (copy) {
    copy.addEventListener("click", function () {
      const done = function () { copy.textContent = "Copied"; };
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text.value).then(done, function () { text.select(); });
      } else {
        text.select();
        try { if (document.execCommand("copy")) done(); } catch (e) { /* selected; copy by hand */ }
      }
    });
  }
})();
