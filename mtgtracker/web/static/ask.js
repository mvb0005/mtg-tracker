// Ask Claude: while a run is going, check on it every few seconds and reload
// the Suggestions page once it's done, so the new suggestions show up.
(() => {
  const status = document.querySelector(".ask-status[data-poll]");
  if (!status) return;
  const url = status.dataset.poll;
  const check = async () => {
    try {
      const resp = await fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" });
      if (resp.ok) {
        const run = await resp.json();
        if (run.status !== "queued" && run.status !== "running") {
          window.location.reload();
          return;
        }
      }
    } catch (_) {
      // offline or restarting: try again on the next tick
    }
    setTimeout(check, 4000);
  };
  setTimeout(check, 4000);
})();
