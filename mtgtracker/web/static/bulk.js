// Suggestions: select several open suggestions (each checkbox belongs to
// #bulk-form) and queue or dismiss them together. "Select all" per theme;
// the bar sticks to the bottom of the screen while anything is selected.
(() => {
  const form = document.getElementById("bulk-form");
  if (!form) return;
  const boxes = () => [...document.querySelectorAll('input[name="ids"][form="bulk-form"]')];
  const count = form.querySelector(".bulk-count");
  const clear = form.querySelector(".bulk-clear");
  const buttons = [...form.querySelectorAll('button[type="submit"]')];

  // A slot's checkbox stands for every option in it ("12,13").
  const size = (box) => box.value.split(",").filter(Boolean).length;
  const update = () => {
    const n = boxes().filter((b) => b.checked).reduce((sum, b) => sum + size(b), 0);
    form.classList.toggle("active", n > 0);
    count.textContent = n ? `${n} selected` : "Select suggestions to act on several at once.";
    for (const b of buttons) b.disabled = n === 0;
    clear.hidden = n === 0;
    for (const all of document.querySelectorAll("input[data-select-theme]")) {
      const mine = boxes().filter((b) => b.dataset.theme === all.dataset.selectTheme);
      const on = mine.filter((b) => b.checked).length;
      all.checked = mine.length > 0 && on === mine.length;
      all.indeterminate = on > 0 && on < mine.length;
    }
  };

  document.addEventListener("change", (event) => {
    const all = event.target.closest?.("input[data-select-theme]");
    if (all) {
      for (const b of boxes()) if (b.dataset.theme === all.dataset.selectTheme) b.checked = all.checked;
    }
    if (all || event.target.matches?.('input[name="ids"]')) update();
  });
  clear.addEventListener("click", () => {
    for (const b of boxes()) b.checked = false;
    update();
  });
  form.addEventListener("submit", (event) => {
    const n = boxes().filter((b) => b.checked).length;
    if (!n) event.preventDefault();
  });
  update();
})();
