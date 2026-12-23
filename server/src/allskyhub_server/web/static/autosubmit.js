// A choice that sends its form at once (<select data-autosubmit>).
(() => {
  for (const select of document.querySelectorAll("[data-autosubmit]")) {
    select.addEventListener("change", () => select.form?.requestSubmit());
  }
})();
