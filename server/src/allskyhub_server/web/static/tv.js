// Roadmap N14: the view for televisions (web/routes_tv.py, devices/tv.py). Before it is
// connected it shows a code and waits; then it plays the scenes the hub describes. Written
// for old browsers: no optional chaining, no async functions. All text goes in as text.
(function () {
  "use strict";
  const root = document.documentElement;
  const body = document.body;
  const stage = document.getElementById("tv");
  const said = body.dataset;

  const get = (url) => fetch(url, { cache: "no-store", credentials: "same-origin" });
  const later = (ms, then) => setTimeout(then, ms);

  // The code

  function askForCode() {
    const shown = document.getElementById("code");
    fetch("/tv/code", { method: "POST", credentials: "same-origin", headers: { "X-CSRF-Token": said.csrf } })
      .then((r) => {
        // The page's token no longer fits its cookie: only a fresh page has a new one.
        if (r.status === 403) later(60000, () => location.reload());
        else if (!r.ok) throw new Error(String(r.status));
        else return r.json();
        return null;
      })
      .then((d) => {
        if (!d) return;
        shown.textContent = `${d.code.slice(0, 3)}\u00a0${d.code.slice(3)}`;
        later(4000, waitForPhone);
      })
      .catch(() => later(60000, askForCode));
  }

  function waitForPhone() {
    get("/tv/stand").then((r) => r.json()).then((d) => {
      if (d.state === "ready") location.replace(`/tv?lang=${d.lang === "en" ? "en" : "de"}`);
      else if (d.state === "expired") askForCode();
      else later(4000, waitForPhone);
    }).catch(() => later(10000, waitForPhone));
  }

  // The scenes

  const REFRESH = 30000;
  const EVENT_MS = 15000;
  let show = null; // the last answer of /tv/daten
  let camera = 0;
  let at = -1;
  let node = null;
  let timer = 0;
  let turn = 0; // counts scene changes: a picture that loads too late is dropped
  let paused = false;
  let failed = 0; // scenes in a row that could not be shown
  let ownRed = null; // the remote's choice, until the setting on the phone changes
  let hubRed = null;
  const seen = {};

  function make(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text) e.textContent = text;
    return e;
  }

  function block(cls, title, line) {
    const box = make("div", `tv-text ${cls}`);
    if (title) box.appendChild(make("p", "tv-title", title));
    if (line) box.appendChild(make("p", "", line));
    // Never quite the same spot, so nothing burns into the screen.
    box.style.transform = `translate(${(Math.random() * 1.6 - 0.8).toFixed(2)}vw, ${(Math.random() * 1.6 - 0.8).toFixed(2)}vh)`;
    return box;
  }

  function hours(list) {
    const ns = "http://www.w3.org/2000/svg";
    const box = make("div", "tv-hours");
    box.appendChild(make("p", "", said.chance));
    const svg = document.createElementNS(ns, "svg");
    const w = 100 / list.length;
    list.forEach((h, i) => {
      const height = h.clear === null ? 0 : 2 + h.clear * 0.8;
      const bar = document.createElementNS(ns, "rect");
      bar.setAttribute("x", `${i * w + w * 0.05}%`);
      bar.setAttribute("width", `${w * 0.9}%`);
      bar.setAttribute("y", `${84 - height}%`);
      bar.setAttribute("height", `${height}%`);
      if (h.good) bar.setAttribute("class", "tv-good");
      const label = document.createElementNS(ns, "text");
      label.setAttribute("x", `${(i + 0.5) * w}%`);
      label.setAttribute("y", "98%");
      label.textContent = String(h.hour);
      svg.appendChild(bar);
      svg.appendChild(label);
    });
    box.appendChild(svg);
    return box;
  }

  // Out of the page; a film also gives its memory back, which old televisions need.
  function drop(box) {
    const film = box.querySelector("video");
    if (film) {
      film.oncanplay = film.onended = film.onerror = null;
      film.pause();
      film.removeAttribute("src");
      film.load();
    }
    if (box.parentNode) box.parentNode.removeChild(box);
  }

  function put(next) {
    const old = node;
    node = next;
    stage.appendChild(next);
    void next.offsetWidth; // the fade starts from nothing
    next.classList.add("tv-on");
    if (old) later(1600, () => drop(old));
  }

  function step(by) {
    clearTimeout(timer);
    const scenes = show ? show.scenes : [];
    if (!scenes.length) return idle();
    if (at + by >= scenes.length && show.cameras > 1 && by > 0) {
      camera = (camera + 1) % show.cameras;
      at = -1;
      return load().then(() => step(1));
    }
    at = Math.max(at + by, by < 0 ? at + by + scenes.length : 0) % scenes.length;
    play(scenes[at], by);
  }

  function idle() {
    const box = make("div", "tv-scene");
    box.appendChild(make("p", "tv-wait", show && show.cameras === 0 ? said.none : said.wait));
    put(box);
    timer = later(REFRESH, () => step(1));
  }

  function play(scene, by) {
    const mine = ++turn;
    const box = make("div", `tv-scene tv-${scene.kind}`);
    const ready = () => {
      if (mine !== turn) return;
      failed = 0;
      put(box);
      if (!paused) timer = later(scene.seconds * 1000, () => step(1));
    };
    // Not there (yet): the next one, but never in a spin when nothing loads at all.
    const skip = () => {
      drop(box);
      if (mine !== turn) return;
      failed += 1;
      if (failed > show.scenes.length) { failed = 0; timer = later(REFRESH, () => step(1)); } else step(by < 0 ? -1 : 1);
    };
    if (scene.kind === "tonight") {
      box.appendChild(block("tv-lt", scene.title, scene.line));
      box.appendChild(block("tv-rt", scene.corner, scene.corner_line));
      if (scene.hours.length) box.appendChild(hours(scene.hours));
      return ready();
    }
    if (scene.kind === "film") {
      const film = document.createElement("video");
      film.muted = true;
      film.setAttribute("muted", "");
      film.setAttribute("playsinline", "");
      let started = false;
      film.oncanplay = () => {
        if (started) return;
        if (mine !== turn) return drop(box);
        started = true;
        ready();
        const p = film.play();
        if (p && p.catch) p.catch(() => { if (mine === turn) step(1); });
      };
      film.onended = () => {
        if (mine !== turn) return;
        if (paused) { film.currentTime = 0; film.play(); } else step(1);
      };
      film.onerror = () => { if (started) { if (mine === turn) step(1); } else skip(); };
      later(25000, () => { if (!started) skip(); });
      film.src = scene.url;
      box.appendChild(film);
    } else {
      const picture = new Image();
      picture.onload = ready;
      picture.onerror = skip;
      picture.src = scene.url;
      box.appendChild(picture);
    }
    box.appendChild(block("tv-lb", scene.title, scene.line));
    box.appendChild(block("tv-rt", show.camera, ""));
    if (scene.corner) box.appendChild(block("tv-rb", scene.corner, scene.corner_line));
  }

  // A newer live image takes the place of the one on the screen.
  function renew(before) {
    const now = show.scenes[at];
    if (!now || !before || now.kind !== "live" || before.kind !== "live" || now.url === before.url) return;
    if (!node || !node.classList.contains("tv-live")) return;
    const shown = node;
    const picture = new Image();
    picture.onload = () => {
      if (node !== shown) return;
      shown.replaceChild(picture, shown.querySelector("img"));
      const title = shown.querySelector(".tv-lb .tv-title");
      if (title) title.textContent = now.title;
    };
    picture.src = now.url;
  }

  function announce(event) {
    if (!event || seen[event.id]) return;
    seen[event.id] = true;
    const box = make("div", "tv-scene tv-event");
    const picture = new Image();
    picture.onload = () => {
      stage.appendChild(box);
      void box.offsetWidth;
      box.classList.add("tv-on");
      later(EVENT_MS, () => {
        box.classList.remove("tv-on");
        later(1600, () => { if (box.parentNode) box.parentNode.removeChild(box); });
      });
    };
    picture.src = event.url;
    box.appendChild(picture);
    box.appendChild(block("tv-lb", event.title, event.line));
  }

  function paint() {
    root.classList.toggle("tv-red", ownRed === null ? Boolean(hubRed) : ownRed);
    root.classList.toggle("tv-paused", paused);
  }

  function load() {
    return get(`/tv/daten?kamera=${camera}`).then((r) => {
      if (r.status === 401) { location.replace("/tv"); throw new Error("disconnected"); }
      if (!r.ok) throw new Error(String(r.status));
      return r.json();
    }).then((d) => {
      const before = show && at >= 0 ? show.scenes[at] : null;
      const kind = before ? before.kind : "";
      show = d;
      // The order changes with the time of day: stay with the scene on the screen.
      if (before && (!d.scenes[at] || d.scenes[at].kind !== kind)) {
        at = d.scenes.findIndex((s) => s.kind === kind);
      }
      if (d.red !== hubRed) { hubRed = d.red; ownRed = null; }
      paint();
      if (before) renew(before);
      announce(d.event);
    }).catch(() => { /* the hub or the network is away: go on with what there is */ });
  }

  document.addEventListener("keydown", (e) => {
    if (!said.connected) return;
    const key = e.keyCode;
    if (key === 39 || key === 37) step(key === 39 ? 1 : -1);
    else if (key === 13 || key === 32 || key === 415 || key === 19 || key === 10252) {
      paused = !paused;
      paint();
      if (paused) clearTimeout(timer); else step(1);
    } else if (key === 403 || key === 82) { // the red button, or R
      ownRed = !root.classList.contains("tv-red");
      paint();
    } else return;
    e.preventDefault();
  });

  if (!said.connected) return askForCode();
  const poll = () => { load().then(() => later(REFRESH, poll)); };
  load().then(() => { step(1); later(REFRESH, poll); });
  // A page open for weeks: fresh once a day, so a new version of the hub arrives.
  later(24 * 3600 * 1000, () => location.reload());
})();
