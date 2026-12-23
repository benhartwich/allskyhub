// The sky calendar's place: search through the hub or the browser's location, rounded to
// 0.1° before it leaves the page (web/routes_calendar.py).
(() => {
  const form = document.querySelector("[data-calendar-form]");
  if (!form) return;
  const en = document.documentElement.lang === "en";
  const t = (de, english) => (en ? english : de);
  const query = form.querySelector("[data-place-query]");
  const results = form.querySelector("[data-place-results]");
  const chosen = form.querySelector("[data-place-chosen]");
  const here = form.querySelector("[data-place-here]");
  const { lat, lon, tz } = form.elements;
  let searched = query.value.trim(); // the text the chosen place belongs to
  if (!tz.value) tz.value = Intl.DateTimeFormat().resolvedOptions().timeZone || "";

  const say = (text) => {
    const li = document.createElement("li");
    li.className = "muted";
    li.textContent = text;
    results.replaceChildren(li);
    results.hidden = false;
  };
  const shown = (field) => (en ? field.value : field.value.replace(".", ","));
  const choose = (name, la, lo) => {
    lat.value = Number(la).toFixed(1);
    lon.value = Number(lo).toFixed(1);
    lat.disabled = lon.disabled = false;
    query.value = searched = name.split(",")[0].slice(0, 100);
    chosen.textContent = `${t("Gewählt:", "Chosen:")} ${query.value || t("Standort", "location")} (${shown(lat)}°${t(" /", ",")} ${shown(lon)}°)`;
    results.hidden = true;
  };
  // Resolves to whether one place is chosen now.
  const search = async () => {
    const q = query.value.trim();
    if (q.length < 2) {
      say(t("Bitte einen Ort eingeben.", "Please enter a place."));
      return false;
    }
    say(t("Suche …", "Searching …"));
    let places;
    try {
      const r = await fetch(`/karte/suche?q=${encodeURIComponent(q)}`);
      if (!r.ok) throw new Error(String(r.status));
      places = await r.json();
    } catch {
      say(t("Die Suche geht gerade nicht. Bitte kurz warten.", "Search is not working right now. Please wait a moment."));
      return false;
    }
    if (!places.length) {
      say(t("Nichts gefunden.", "Nothing found."));
      return false;
    }
    if (places.length === 1) {
      choose(places[0].name, places[0].lat, places[0].lon);
      return true;
    }
    results.replaceChildren(
      ...places.map((p) => {
        const li = document.createElement("li");
        const b = document.createElement("button");
        b.type = "button";
        b.className = "link";
        b.textContent = p.name;
        b.addEventListener("click", () => choose(p.name, p.lat, p.lon));
        li.append(b);
        return li;
      }),
    );
    return false;
  };

  form.querySelector("[data-place-search]").addEventListener("click", search);
  form.addEventListener("submit", async (event) => {
    if (!lat.disabled && query.value.trim() === searched) return;
    event.preventDefault(); // a typed place that was not looked up yet
    if (await search()) form.submit();
  });
  if (navigator.geolocation) {
    here.hidden = false;
    here.addEventListener("click", () => {
      say(t("Standort wird bestimmt …", "Finding your location …"));
      navigator.geolocation.getCurrentPosition(
        (p) => choose("", p.coords.latitude, p.coords.longitude),
        () => say(t("Der Standort ist nicht verfügbar.", "The location is not available.")),
        { maximumAge: 600000, timeout: 10000 },
      );
    });
  }
})();
