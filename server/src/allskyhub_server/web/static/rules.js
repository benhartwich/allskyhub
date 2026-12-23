// The value beside each slider of a notification rule (web/routes_rules.py).
(() => {
  const en = document.documentElement.lang === "en";
  const show = (input) => {
    const out = input.parentElement.querySelector("output");
    if (!out) return;
    const step = String(input.step || "1");
    const digits = step.includes(".") ? step.split(".")[1].length : 0;
    const value = Number(input.value).toFixed(digits);
    out.textContent = (en ? value : value.replace(".", ",")) + (input.dataset.unit || "");
  };
  document.querySelectorAll('.rule-form input[type="range"]').forEach(show);
  document.addEventListener("input", (event) => {
    if (event.target instanceof HTMLInputElement && event.target.type === "range") show(event.target);
  });
})();
