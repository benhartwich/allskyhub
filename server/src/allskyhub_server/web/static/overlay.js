// Overlays on the live image: constellations (roadmap H1), aircraft (H3) and the layers of
// draft 1, each with its
// own switch for the whole page, remembered per browser; survives the live image's htmx
// refresh (state on <html>).
(() => {
  const KINDS = {
    "": ["ash-sky-overlay", "sky-on"],
    air: ["ash-air-overlay", "air-on"],
    // Draft 1: stars, grid, moon and planets, satellites (devices/sky_layers.py).
    stars: ["ash-stars-overlay", "stars-on"],
    grid: ["ash-grid-overlay", "grid-on"],
    planets: ["ash-planets-overlay", "planets-on"],
    sats: ["ash-sats-overlay", "sats-on"],
    // Draft B: weather balloons (devices/radiosondes.py).
    balloons: ["ash-balloons-overlay", "balloons-on"],
    // Draft 6: meteors and overflights over a saved frame (sky_history.js).
    events: ["ash-events-overlay", "events-on"],
    // Names over the Milky Way picture (devices/stack_sights.py).
    sights: ["ash-sights-overlay", "sights-on"],
  };
  const root = document.documentElement;
  const sync = () => {
    document.querySelectorAll("[data-overlay-toggle]").forEach((b) => {
      const [, cls] = KINDS[b.dataset.overlayToggle] || KINDS[""];
      b.setAttribute("aria-pressed", String(root.classList.contains(cls)));
    });
  };
  for (const [key, cls] of Object.values(KINDS)) {
    try {
      if (localStorage.getItem(key) === "1") root.classList.add(cls);
    } catch {
      // no storage (private window): the switch still works for this page
    }
  }
  document.addEventListener("click", (e) => {
    const button = e.target.closest("[data-overlay-toggle]");
    if (!button) return;
    const [key, cls] = KINDS[button.dataset.overlayToggle] || KINDS[""];
    const on = root.classList.toggle(cls);
    try {
      localStorage.setItem(key, on ? "1" : "0");
    } catch {
      // see above
    }
    sync();
  });
  document.addEventListener("DOMContentLoaded", sync);
  document.addEventListener("htmx:afterSwap", sync);
})();
