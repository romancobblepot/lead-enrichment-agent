// Show the credit forecast for the values on screen without saving them.
(() => {
  const button = document.getElementById("check-forecast");
  const box = document.getElementById("forecast");
  const form = button.form;

  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      const response = await fetch("/settings/forecast", { method: "POST", body: new URLSearchParams(new FormData(form)) });
      if (!response.ok || response.redirected) throw new Error("not signed in");
      box.innerHTML = await response.text();  // our own server-rendered, escaped fragment
      box.classList.remove("stale");
    } catch {
      box.textContent = "Could not work it out. Reload the page and try again.";
    } finally {
      button.disabled = false;
    }
  });

  // The date picker only shows when a date is being chosen.
  const mode = document.getElementById("next-run-mode");
  const when = document.getElementById("next-run-when");
  const picker = form.elements.next_run_at;
  const local = document.getElementById("next-run-local");
  const show = () => {
    when.hidden = mode.value !== "at";
    const date = new Date(picker.value + "Z");
    local.textContent = picker.value && !isNaN(date) ? `Your time: ${date.toLocaleString([], { dateStyle: "medium", timeStyle: "short", hour12: true })}` : "";
  };
  // Separate calendar and time popups. Together they fill the hidden "YYYY-MM-DDTHH:MM" (UTC) field; if the
  // library did not load, the plain input stays in use.
  let calendar = null;
  if (window.flatpickr) {
    const [day = "", time = ""] = picker.value.split("T");
    const dayBox = document.getElementById("next-run-date");
    const timeBox = document.getElementById("next-run-time");
    const combine = () => {
      if (dayBox.value && !timeBox.value) clock.setDate("14:00");  // a date alone would not be a run time
      picker.value = dayBox.value ? `${dayBox.value}T${timeBox.value}` : "";
      picker.dispatchEvent(new Event("input", { bubbles: true }));
    };
    const today = new Date().toISOString().slice(0, 10);
    calendar = window.flatpickr(dayBox, {
      disableMobile: true, dateFormat: "Y-m-d", altInput: true, altFormat: "D, j M Y", defaultDate: day || null,
      // Not set for a date already in the past, which the limit would silently erase.
      minDate: day && day < today ? null : today,
      onChange: () => setTimeout(combine),
    });
    const clock = window.flatpickr(timeBox, {
      disableMobile: true, enableTime: true, noCalendar: true, time_24hr: false, minuteIncrement: 5,
      dateFormat: "H:i", altInput: true, altFormat: "h:i K", defaultDate: time || null, onChange: () => setTimeout(combine),
    });
    calendar.altInput.placeholder = "Pick a date";
    clock.altInput.placeholder = "Pick a time";
    picker.type = "hidden";
    document.getElementById("next-run-split").hidden = false;
    const plain = document.getElementById("next-run-plain");
    plain.replaceWith(picker);
  }

  mode.addEventListener("change", () => {
    show();
    if (mode.value === "at" && calendar) setTimeout(() => calendar.open());
  });
  picker.addEventListener("input", show);
  show();

  // Saving can start a paid run at once, so ask first.
  form.addEventListener("submit", (event) => {
    const due = mode.value === "now" || (picker.value && new Date(picker.value + "Z") <= new Date());
    if (!form.elements.schedule_enabled.checked || !due) return;
    const credits = 2 * Number(form.elements.leads_per_run.value);  // the most a run can spend
    if (!confirm(`This starts a run within a minute, using up to ${credits} Apollo credits. Save and run?\n\nTo save without running now, press Cancel and set Scheduled run to Choose date and time.`)) event.preventDefault();
  });

  // Recipient rows.
  const list = document.getElementById("recipient-list");
  document.getElementById("add-recipient").addEventListener("click", () => {
    list.append(document.getElementById("recipient-row").content.cloneNode(true));
    list.lastElementChild.querySelector("input").focus();
  });
  list.addEventListener("click", (event) => {
    if (event.target.classList.contains("remove-recipient")) event.target.closest(".recipient").remove();
  });

  // Fade the answer once the inputs it was worked out from change.
  form.addEventListener("input", () => box.classList.add("stale"));
})();
