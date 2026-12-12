// Timelapse player with a magnifier (Benjamin, 2026-12-12): every <video class="product-video">
// gets its own controls instead of the browser's: seek bar with milliseconds, ±1 s / ±10 s,
// single frames, loop, full screen, speeds 0.1× to 2× and a round magnifier ("Lupe") that
// follows the pointer. Mouse wheel over the magnifier zooms (1.5× to 8×), Ctrl + wheel
// changes its size. Keys while the player has focus: space play/pause, ← → one frame,
// Shift + ← → one second, L magnifier, F full screen.
// The frame rate comes from data-fps, else it is measured while playing (agent default 25).
// Videos swapped in by htmx are set up too.
(() => {
  const tr = (de, en) => (document.documentElement.lang === "en" ? en : de);
  const SPEEDS = [0.1, 0.25, 0.5, 1, 2];
  const ZOOM_MIN = 1.5;
  const ZOOM_MAX = 8;
  const SIZE_MIN = 120;
  const SIZE_MAX = 600;
  const store = {
    get(key, fallback, min, max) {
      try {
        const v = Number(localStorage.getItem(`vp-${key}`));
        return Number.isFinite(v) && v > 0 ? Math.min(max, Math.max(min, v)) : fallback;
      } catch {
        return fallback;
      }
    },
    set(key, value) {
      try {
        localStorage.setItem(`vp-${key}`, String(value));
      } catch {
        /* private window: settings are not kept */
      }
    },
  };
  const num = (x, digits) =>
    x.toFixed(digits).replace(".", document.documentElement.lang === "en" ? "." : ",");
  const clock = (s) => {
    if (!Number.isFinite(s)) s = 0;
    const m = Math.floor(s / 60);
    const rest = s - m * 60;
    return `${String(m).padStart(2, "0")}:${rest.toFixed(3).padStart(6, "0")}`;
  };

  const setup = (video) => {
    if (video.dataset.vp) return;
    video.dataset.vp = "1";
    video.controls = false;
    video.removeAttribute("controls");
    video.loop = true;

    const box = document.createElement("div");
    box.className = "vp";
    box.tabIndex = 0;
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", video.getAttribute("aria-label") || tr("Zeitraffer", "Timelapse"));
    video.replaceWith(box);
    const stage = document.createElement("div");
    stage.className = "vp-stage";
    stage.append(video);
    const lens = document.createElement("div");
    lens.className = "vp-lens";
    lens.hidden = true;
    const canvas = document.createElement("canvas");
    lens.append(canvas);
    stage.append(lens);
    box.append(stage);

    const bar = document.createElement("div");
    bar.className = "vp-bar";
    const speedButtons = SPEEDS.map(
      (s) => `<button type="button" data-speed="${s}">${num(s, s < 0.25 ? 1 : s < 1 ? 2 : 0).replace(/[,.]?0+$/, "")}×</button>`,
    ).join("");
    bar.innerHTML = `
      <div class="vp-seek">
        <input type="range" min="0" max="1000" step="1" value="0" aria-label="${tr("Position", "Position")}">
        <span class="vp-time">00:00.000 / 00:00.000</span>
      </div>
      <div class="vp-row">
        <button type="button" data-step="-10">−10 s</button>
        <button type="button" data-step="-1">−1 s</button>
        <button type="button" data-frame="-1">◀ ${tr("Bild", "Frame")}</button>
        <button type="button" data-act="play" class="vp-play">▶ ${tr("Abspielen", "Play")}</button>
        <button type="button" data-frame="1">${tr("Bild", "Frame")} ▶</button>
        <button type="button" data-step="1">+1 s</button>
        <button type="button" data-step="10">+10 s</button>
        <button type="button" data-act="loop" aria-pressed="true">↻ ${tr("Schleife", "Loop")}</button>
        <button type="button" data-act="full" aria-label="${tr("Vollbild", "Full screen")}">⛶</button>
        <button type="button" data-act="lens" aria-pressed="false">🔍 ${tr("Lupe", "Magnifier")}</button>
      </div>
      <div class="vp-row vp-lens-row" hidden>
        <span>${tr("Vergrößerung", "Magnification")}: <strong class="vp-zoom"></strong>
          <span class="muted vp-hint">· ${tr("Mausrad zum Zoomen", "mouse wheel to zoom")}</span></span>
        <label>${tr("Größe", "Size")}: <input type="range" class="vp-size" min="${SIZE_MIN}" max="${SIZE_MAX}" step="5">
          <strong class="vp-size-text"></strong>
          <span class="muted vp-hint">· ${tr("Strg + Mausrad: Größe", "Ctrl + wheel: size")}</span></label>
      </div>
      <div class="vp-row"><span class="muted">${tr("Geschwindigkeit", "Speed")}:</span>${speedButtons}</div>
      <p class="muted small vp-info"><span class="vp-frame"></span><span class="vp-keys"> · ${tr("Tastatur", "Keys")}: ${tr("Leertaste", "Space")} ${tr("Abspielen/Pause", "play/pause")} · ← → ${tr("Bild", "frame")} · Shift + ← → 1 s</span></p>`;
    box.append(bar);

    const $ = (sel) => bar.querySelector(sel);
    const seek = $(".vp-seek input");
    const time = $(".vp-time");
    const play = $('[data-act="play"]');
    const loop = $('[data-act="loop"]');
    const lensButton = $('[data-act="lens"]');
    const lensRow = $(".vp-lens-row");
    const zoomText = $(".vp-zoom");
    const sizeInput = $(".vp-size");
    const sizeText = $(".vp-size-text");
    const info = $(".vp-frame");

    let fps = Number(video.dataset.fps) || 0;
    let measured = 0;
    let zoom = store.get("zoom", 2, ZOOM_MIN, ZOOM_MAX);
    let size_ = store.get("size", 260, SIZE_MIN, SIZE_MAX);
    let lensOn = false;
    let pointer = null; // last pointer position over the video, in stage pixels
    let scrubbing = false;

    const frameRate = () => fps || measured || 25;
    // Frame k covers [k/fps, (k+1)/fps); stepFrame aims at its middle.
    const frameNo = () => Math.floor(video.currentTime * frameRate() + 1e-6);

    const showTime = () => {
      const d = video.duration;
      if (!scrubbing && Number.isFinite(d) && d > 0) seek.value = String(Math.round((video.currentTime / d) * 1000));
      time.textContent = `${clock(video.currentTime)} / ${clock(d)}`;
      const rate = fps || measured;
      info.textContent = [
        rate ? `${tr("Bildrate", "Frame rate")}: ${Math.round(rate)} fps` : "",
        `${tr("Bild", "Frame")}: ${frameNo()}`,
      ]
        .filter(Boolean)
        .join(" · ");
    };
    const showPlay = () => {
      play.textContent = video.paused ? `▶ ${tr("Abspielen", "Play")}` : `❚❚ ${tr("Pause", "Pause")}`;
    };
    const showSpeed = () => {
      for (const b of bar.querySelectorAll("[data-speed]")) {
        b.setAttribute("aria-pressed", String(Number(b.dataset.speed) === video.playbackRate));
      }
    };
    const showLensSettings = () => {
      zoomText.textContent = `${num(zoom, zoom % 1 ? 1 : 0)}×`;
      sizeInput.value = String(size_);
      sizeText.textContent = `${size_} px`;
    };

    const jump = (t) => {
      const d = Number.isFinite(video.duration) ? video.duration : 0;
      video.currentTime = Math.min(Math.max(t, 0), d);
      showTime();
    };
    const stepFrame = (n) => {
      video.pause();
      // Aim at the middle of the target frame, so rounding never lands on the old one.
      jump((frameNo() + n + 0.5) / frameRate());
    };
    const toggle = () => (video.paused ? video.play().catch(() => {}) : video.pause());

    // The part of the stage the picture covers (object-fit: contain leaves bars).
    const picture = () => {
      const w = stage.clientWidth;
      const h = stage.clientHeight;
      const vw = video.videoWidth || w;
      const vh = video.videoHeight || h;
      const scale = Math.min(w / vw, h / vh);
      return { x: (w - vw * scale) / 2, y: (h - vh * scale) / 2, scale };
    };
    const drawLens = () => {
      if (!lensOn || !pointer || !video.videoWidth) {
        lens.hidden = true;
        return;
      }
      lens.hidden = false;
      const p = picture();
      const vw = (video.videoWidth || 1) * p.scale;
      const vh = (video.videoHeight || 1) * p.scale;
      pointer = {
        x: Math.min(Math.max(pointer.x, p.x), p.x + vw),
        y: Math.min(Math.max(pointer.y, p.y), p.y + vh),
      };
      const size = Math.min(size_, Math.round(Math.min(vw, vh) * 0.8));
      lens.style.width = lens.style.height = `${size}px`;
      lens.style.left = `${pointer.x - size / 2}px`;
      lens.style.top = `${pointer.y - size / 2}px`;
      const dpr = window.devicePixelRatio || 1;
      const px = Math.round(size * dpr);
      if (canvas.width !== px) canvas.width = canvas.height = px;
      const cx = (pointer.x - p.x) / p.scale; // the video pixel under the pointer
      const cy = (pointer.y - p.y) / p.scale;
      const half = size / 2 / (zoom * p.scale); // video pixels from the centre to the rim
      const ctx = canvas.getContext("2d");
      if (!ctx) return;
      ctx.fillStyle = "#000";
      ctx.fillRect(0, 0, px, px);
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(video, cx - half, cy - half, half * 2, half * 2, 0, 0, px, px);
    };
    // Redraw with every new video frame while the magnifier is on.
    // One chain at most: a paused video sends no frames, so an old chain would still wait.
    let chain = 0;
    const follow = () => {
      chain = 0;
      if (!lensOn) return;
      drawLens();
      chain =
        "requestVideoFrameCallback" in video
          ? video.requestVideoFrameCallback(follow)
          : requestAnimationFrame(follow);
    };
    const stopFollow = () => {
      if (!chain) return;
      if ("cancelVideoFrameCallback" in video) video.cancelVideoFrameCallback(chain);
      else cancelAnimationFrame(chain);
      chain = 0;
    };
    const setLens = (on) => {
      lensOn = on;
      lensButton.setAttribute("aria-pressed", String(on));
      lensRow.hidden = !on;
      stage.classList.toggle("vp-lensing", on);
      stopFollow();
      if (on) {
        showLensSettings();
        follow();
      } else drawLens();
    };

    // Measure the frame rate from consecutive frames while playing at 1×.
    if ("requestVideoFrameCallback" in video && !fps) {
      let last = null;
      const samples = [];
      const measure = (_now, meta) => {
        if (last && video.playbackRate === 1 && meta.presentedFrames - last.frames === 1) {
          const dt = meta.mediaTime - last.time;
          if (dt > 0.005 && dt < 0.5) samples.push(1 / dt);
        }
        last = { frames: meta.presentedFrames, time: meta.mediaTime };
        if (samples.length >= 12) {
          samples.sort((a, b) => a - b);
          measured = samples[Math.floor(samples.length / 2)];
          showTime();
          return;
        }
        video.requestVideoFrameCallback(measure);
      };
      video.requestVideoFrameCallback(measure);
    }

    bar.addEventListener("click", (e) => {
      const b = e.target instanceof Element ? e.target.closest("button") : null;
      if (!b) return;
      if (b.dataset.step) jump(video.currentTime + Number(b.dataset.step));
      else if (b.dataset.frame) stepFrame(Number(b.dataset.frame));
      else if (b.dataset.speed) {
        video.playbackRate = Number(b.dataset.speed);
        showSpeed();
      } else if (b.dataset.act === "play") toggle();
      else if (b.dataset.act === "loop") {
        video.loop = !video.loop;
        loop.setAttribute("aria-pressed", String(video.loop));
      } else if (b.dataset.act === "full") {
        if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
        else if (box.requestFullscreen) box.requestFullscreen().catch(() => {});
        else if (video.webkitEnterFullscreen) video.webkitEnterFullscreen(); // iPhone
      } else if (b.dataset.act === "lens") setLens(!lensOn);
    });
    seek.addEventListener("input", () => {
      scrubbing = true;
      if (Number.isFinite(video.duration)) jump((Number(seek.value) / 1000) * video.duration);
    });
    seek.addEventListener("change", () => (scrubbing = false));
    sizeInput.addEventListener("input", () => {
      size_ = Number(sizeInput.value);
      store.set("size", size_);
      showLensSettings();
      drawLens();
    });

    const place = (e) => {
      const r = stage.getBoundingClientRect();
      pointer = { x: e.clientX - r.left, y: e.clientY - r.top };
      drawLens();
    };
    stage.addEventListener("pointermove", place);
    stage.addEventListener("pointerdown", (e) => {
      if (lensOn) {
        place(e);
        stage.setPointerCapture(e.pointerId);
      }
    });
    stage.addEventListener("pointerleave", (e) => {
      if (e.pointerType === "mouse") {
        pointer = null;
        drawLens();
      }
    });
    stage.addEventListener("click", () => {
      if (!lensOn) toggle();
    });
    stage.addEventListener(
      "wheel",
      (e) => {
        if (!lensOn || !pointer) return;
        e.preventDefault();
        const up = e.deltaY < 0;
        if (e.ctrlKey) {
          size_ = Math.min(SIZE_MAX, Math.max(SIZE_MIN, size_ + (up ? 20 : -20)));
          store.set("size", size_);
        } else {
          zoom = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, Math.round((zoom + (up ? 0.5 : -0.5)) * 2) / 2));
          store.set("zoom", zoom);
        }
        showLensSettings();
        drawLens();
      },
      { passive: false },
    );

    box.addEventListener("keydown", (e) => {
      if (e.target instanceof HTMLInputElement && e.key !== " ") return;
      if (e.key === " ") {
        if (e.target instanceof HTMLButtonElement) return; // the button itself
        e.preventDefault();
        toggle();
      } else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        e.preventDefault();
        const dir = e.key === "ArrowLeft" ? -1 : 1;
        if (e.shiftKey) jump(video.currentTime + dir);
        else stepFrame(dir);
      } else if (e.key === "l" || e.key === "L") setLens(!lensOn);
      else if (e.key === "f" || e.key === "F") $('[data-act="full"]').click();
    });

    video.addEventListener("timeupdate", showTime);
    video.addEventListener("seeked", () => {
      showTime();
      drawLens();
    });
    video.addEventListener("loadedmetadata", showTime);
    video.addEventListener("play", showPlay);
    video.addEventListener("pause", showPlay);
    video.addEventListener("ratechange", showSpeed);
    showTime();
    showPlay();
    showSpeed();
  };

  const scan = (root) => {
    for (const v of root.querySelectorAll("video.product-video")) setup(v);
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => scan(document));
  else scan(document);
  document.addEventListener("htmx:afterSwap", (e) => {
    if (e.target instanceof Element) scan(e.target);
  });
})();
