// Ask Claude. Buttons say "Asking Claude…" from the click. While a request
// runs, the progress panel shows each model's steps as they happen (polled
// every 2 s, drawn with textContent) and a ticking timer; once every run is
// over the page reloads once, so the new suggestions show up.
(() => {
  for (const form of document.querySelectorAll(".ask-form, .ask-more")) {
    form.addEventListener("submit", () => {
      const button = form.querySelector("button[data-busy]");
      if (!button) return;
      // After the submit has been queued, so the click still sends the form.
      setTimeout(() => {
        button.disabled = true;
        button.textContent = button.dataset.busy;
      });
    });
  }

  const panel = document.querySelector(".ask-progress[data-poll]");
  if (!panel) return;
  const url = panel.dataset.poll;
  const clock = panel.querySelector(".ask-elapsed");
  let elapsed = Number(clock?.dataset.elapsed || 0);
  const states = { queued: "Waiting", running: "Researching", done: "Done", failed: "Failed" };

  const show = () => {
    if (!clock) return;
    const s = Math.max(0, Math.floor(elapsed));
    clock.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  };
  setInterval(() => { elapsed += 1; show(); }, 1000);

  const draw = (run) => {
    const item = panel.querySelector(`.ask-run[data-run="${run.id}"]`);
    if (!item) return false;  // a fallback run started: the page doesn't have its row yet
    const state = item.querySelector(".ask-run-state");
    if (state) state.textContent = states[run.status] || run.status;
    const list = item.querySelector(".ask-steps");
    list.replaceChildren(...run.steps.map((step, i) => {
      const li = document.createElement("li");
      li.textContent = step;
      if (i === run.steps.length - 1 && run.status === "running") li.className = "current";
      return li;
    }));
    return true;
  };

  const check = async () => {
    try {
      const resp = await fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" });
      if (resp.ok) {
        const req = await resp.json();
        if (req.status !== "queued" && req.status !== "running") {
          window.location.reload();
          return;
        }
        elapsed = req.elapsed;
        show();
        if (!req.runs.every(draw)) {
          window.location.reload();
          return;
        }
      }
    } catch (_) {
      // offline or restarting: try again on the next tick
    }
    setTimeout(check, 2000);
  };
  setTimeout(check, 1000);
})();
