// Tick-box filter lists: keep the summary current, and close a list on Escape or a click elsewhere.
(() => {
  const lists = document.querySelectorAll(".multi details");
  for (const list of lists) {
    list.addEventListener("change", () => {
      const ticked = list.querySelectorAll("input:checked");
      list.querySelector("summary").textContent =
        !ticked.length ? "All" : ticked.length === 1 ? ticked[0].value : `${ticked.length} selected`;
    });
  }
  document.addEventListener("click", (event) => {
    if (event.target.classList.contains("clear-all")) {
      const list = event.target.closest("details");
      for (const box of list.querySelectorAll("input:checked")) box.checked = false;
      list.dispatchEvent(new Event("change"));
    }
    for (const list of lists) if (!list.contains(event.target)) list.open = false;
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    for (const list of lists) if (list.open) { list.open = false; list.querySelector("summary").focus(); }
  });
})();
