// Suggestions: "Replace a different card" opens one shared picker dialog
// (#recut-dialog) of the deck's cards by type, pointed at that suggestion.
// Tapping a tile submits the suggestion's /replaces form with that card;
// "Nothing" makes it a plain addition. Without this script, each suggestion's
// own <details> text box does the same.
(() => {
  const dialog = document.getElementById("recut-dialog");
  if (!dialog || typeof dialog.showModal !== "function") return;
  const form = dialog.querySelector("form");
  const filter = dialog.querySelector(".recut-filter");
  const tiles = [...dialog.querySelectorAll(".pick-tile")];
  const sections = [...dialog.querySelectorAll(".recut-section")];
  const empty = dialog.querySelector(".recut-empty");
  const nameSlot = dialog.querySelector("[data-recut-name]");
  const currentSlot = dialog.querySelector("[data-recut-current]");
  const none = dialog.querySelector('.pick-none');

  const applyFilter = () => {
    const q = filter.value.trim().toLowerCase();
    let shown = 0;
    for (const tile of tiles) {
      const match = !q || tile.dataset.name.includes(q);
      tile.hidden = !match;
      shown += match;
    }
    for (const section of sections) {
      section.hidden = !section.querySelector(".pick-tile:not([hidden])");
    }
    empty.hidden = shown > 0;
  };
  filter.addEventListener("input", applyFilter);
  // Enter in the filter picks the only match instead of submitting nothing.
  filter.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    const visible = tiles.filter((t) => !t.hidden);
    if (visible.length === 1) form.requestSubmit(visible[0]);
  });

  const open = (summary) => {
    form.action = summary.dataset.recut;
    nameSlot.textContent = summary.dataset.cardName;
    const current = summary.dataset.current || "";
    currentSlot.textContent = current ? `It replaces ${current} now.` : "It replaces nothing now.";
    none.hidden = !current;
    for (const tile of tiles) {
      const isCurrent = tile.value === current;
      tile.classList.toggle("current", isCurrent);
      tile.disabled = isCurrent;
    }
    filter.value = "";
    applyFilter();
    dialog.showModal();
    // Phones: don't pop the keyboard over the cards; elsewhere, type to filter.
    if (window.matchMedia("(hover: hover)").matches) filter.focus();
    const cur = dialog.querySelector(".pick-tile.current");
    if (cur) cur.scrollIntoView({ block: "center" });
  };

  for (const summary of document.querySelectorAll("summary[data-recut]")) {
    summary.addEventListener("click", (event) => {
      event.preventDefault();
      open(summary);
    });
  }
  dialog.querySelector("[data-recut-close]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();  // a click on the backdrop
  });
  form.addEventListener("submit", () => {
    for (const button of form.querySelectorAll("button")) button.classList.add("busy");
  });
})();
