// Leads and Runs filters: show the date boxes only for a custom range, and apply a new page size at once.
(() => {
  const form = document.querySelector(".filter-form");
  const period = document.getElementById("period");
  const range = form.querySelector(".custom-range");

  if (window.flatpickr) {
    for (const box of range.querySelectorAll('input[type="date"]')) {
      box.type = "text";
      const picker = window.flatpickr(box, { disableMobile: true, dateFormat: "Y-m-d", altInput: true, altFormat: "j M Y" });
      picker.altInput.placeholder = "Any date";
    }
  }
  const show = () => { range.hidden = period.value !== "custom"; };
  period.addEventListener("change", show);
  show();

  document.getElementById("per").addEventListener("change", () => form.requestSubmit());
})();
