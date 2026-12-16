// The year in review (year_review.html): a card as a 1080×1920 PNG, or all cards as one
// video (Benjamin, 2026-12-15: sharing a year should not mean downloading every picture),
// shared through the phone's share sheet where it can take files, else downloaded. The
// SVG is drawn as it is; its pictures and the font go in as data URLs, since an SVG drawn
// as an image loads nothing itself. The video is recorded in the browser from a canvas
// (MediaRecorder): MP4 where the browser can, else WebM; without it there is no button.
// With music (Benjamin, 2026-12-16) if the page names a piece (data-music) and the switch
// is on: the piece goes into the recording only, never to the loudspeaker; if it cannot
// be loaded or decoded, the video is silent.
(() => {
  const asData = async (url) => {
    const response = await fetch(url, { credentials: "same-origin" });
    if (!response.ok) throw new Error(String(response.status));
    const blob = await response.blob();
    return await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(blob);
    });
  };

  const WIDTH = 1080;
  const HEIGHT = 1920;
  // Benjamin, 2026-12-16: the cards were partly too fast, need no zoom, and should show
  // at the top how long each one stays.
  const HOLD_MS = 4000; // a card alone
  const FADE_MS = 500; // one card into the next
  // The bar of the cards (_year_card.html, data-yr-bar): one piece per card.
  const BAR = { x: 64, y: 64, width: 952, height: 8, gap: 12, color: "#eef1fb", on: 0.95, off: 0.2 };
  const LATE_MS = 100; // the most a late frame moves the cards on
  const TAIL_MS = 400; // the last frame stays this long, so the encoder gets all of it
  // H.264 level 4.0: 1080×1920 at 30 fps does not fit a lower one (High, then Baseline).
  const VIDEO_TYPES = [
    "video/mp4;codecs=avc1.640028",
    "video/mp4;codecs=avc1.42E028",
    "video/mp4",
    "video/webm;codecs=vp9",
    "video/webm",
  ];
  // With sound the recorder wants the audio codec named too (AAC, Opus). Plain MP4 comes
  // last here: a browser without AAC fills it with VP9 and Opus, which few players read.
  const SOUND_TYPES = [
    "video/mp4;codecs=avc1.640028,mp4a.40.2",
    "video/mp4;codecs=avc1.42E028,mp4a.40.2",
    "video/webm;codecs=vp9,opus",
    "video/webm",
    "video/mp4",
  ];
  const MUSIC_GAIN = 0.8;
  const MUSIC_IN_MS = 400; // the piece comes in
  const RESUME_MS = 1000; // how long the sound's context may take to run
  const MUSIC_OUT_MS = 2000; // and goes out with the last card

  // The kinds this browser says it can record, best first. It does not know the size
  // of the picture, so a kind can still fail: the next one is tried then.
  const videoTypes = (all = VIDEO_TYPES) => {
    const canvas = document.createElement("canvas");
    if (typeof MediaRecorder === "undefined" || !canvas.captureStream) return [];
    return all.filter((type) => MediaRecorder.isTypeSupported(type));
  };

  // The piece, decoded. The callback form too: older Safari has no promise here.
  const music = async (context, url) => {
    const response = await fetch(url, { credentials: "same-origin" });
    if (!response.ok) throw new Error(String(response.status));
    const data = await response.arrayBuffer();
    return await new Promise((resolve, reject) => {
      const promise = context.decodeAudioData(data, resolve, reject);
      if (promise && promise.then) promise.then(resolve, reject);
    });
  };

  const draw = async (svg, font, bar = true) => {
    const copy = svg.cloneNode(true);
    if (!bar) for (const piece of copy.querySelectorAll("[data-yr-bar]")) piece.remove();
    for (const image of copy.querySelectorAll("image")) {
      try {
        image.setAttribute("href", await asData(image.getAttribute("href") || ""));
      } catch {
        image.remove(); // gone from the archive: the card works without it
      }
    }
    if (font) {
      try {
        const style = document.createElementNS("http://www.w3.org/2000/svg", "style");
        style.textContent =
          '@font-face{font-family:"Space Grotesk";font-weight:300 700;src:url(' +
          (await asData(font)) + ') format("woff2")}';
        copy.insertBefore(style, copy.firstChild);
      } catch {
        // the system font then
      }
    }
    const text = new XMLSerializer().serializeToString(copy);
    const image = new Image();
    image.src = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(text);
    await image.decode();
    return image;
  };

  const render = async (svg, font) => {
    const canvas = await still(svg, font);
    return await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
  };

  // A card as plain pixels. Drawn from the SVG, every video frame would lay the card out
  // and scale its photos again; that takes longer than a frame and the video stumbles.
  // In the video the bar is drawn by record(), so the card comes without its own (`bar`).
  const still = async (svg, font, bar = true) => {
    const canvas = document.createElement("canvas");
    canvas.width = WIDTH;
    canvas.height = HEIGHT;
    canvas.getContext("2d").drawImage(await draw(svg, font, bar), 0, 0, WIDTH, HEIGHT);
    return canvas;
  };

  // All cards one after the other, each fading into the next, under a bar that fills
  // while its card shows (it follows the cards' time and does not fade). The
  // video's time is the recorder's wall clock, the cards' time is counted here: a frame
  // that came late moves the cards on by at most LATE_MS, so a stall makes a card stay
  // longer and never skips a fade or a card (Benjamin, 2026-12-16: two cards faded, then
  // two flashed by and the video ended).
  // Whether the context runs, asking it once more and waiting at most a second.
  const running = async (context) => {
    if (context.state === "running") return true;
    await Promise.race([
      context.resume().catch(() => {}),
      new Promise((resolve) => setTimeout(resolve, RESUME_MS)),
    ]);
    return context.state === "running";
  };

  // `sound` is {context, buffer} or null. The piece repeats if the video is longer (more
  // cards, a slow phone) and its loudness follows the cards' time: out with the last card.
  const record = async (images, type, progress, sound) => {
    const canvas = document.createElement("canvas");
    canvas.width = WIDTH;
    canvas.height = HEIGHT;
    const ctx = canvas.getContext("2d");
    const stream = canvas.captureStream(30);
    let source = null;
    let gain = null;
    let output = null;
    if (sound) {
      source = sound.context.createBufferSource();
      source.buffer = sound.buffer;
      source.loop = true;
      gain = sound.context.createGain();
      gain.gain.value = 0;
      output = sound.context.createMediaStreamDestination();
      source.connect(gain);
      gain.connect(output);
      for (const track of output.stream.getAudioTracks()) stream.addTrack(track);
    }
    const quiet = () => {
      if (!source) return;
      try {
        source.stop();
      } catch {
        // never started
      }
      source.disconnect();
      gain.disconnect();
      for (const track of output.stream.getTracks()) track.stop();
      source = null;
    };
    let recorder;
    try {
      recorder = new MediaRecorder(stream, { mimeType: type, videoBitsPerSecond: 6_000_000 });
    } catch (error) {
      quiet();
      throw error;
    }
    const parts = [];
    recorder.ondataavailable = (event) => {
      if (event.data.size) parts.push(event.data);
    };
    const stopped = new Promise((resolve, reject) => {
      recorder.onstop = resolve;
      recorder.onerror = () => reject(new Error("recorder"));
    });
    const step = HOLD_MS + FADE_MS;
    const total = images.length * step;
    const card = (index, alpha) => {
      ctx.globalAlpha = alpha;
      ctx.drawImage(images[index], 0, 0, WIDTH, HEIGHT);
    };
    const piece = (BAR.width - BAR.gap * (images.length - 1)) / images.length;
    const pill = (x, width, alpha) => {
      if (width <= 0) return;
      const r = Math.min(BAR.height / 2, width / 2);
      ctx.globalAlpha = alpha;
      ctx.beginPath();
      ctx.moveTo(x + r, BAR.y);
      ctx.arcTo(x + width, BAR.y, x + width, BAR.y + BAR.height, r);
      ctx.arcTo(x + width, BAR.y + BAR.height, x, BAR.y + BAR.height, r);
      ctx.arcTo(x, BAR.y + BAR.height, x, BAR.y, r);
      ctx.arcTo(x, BAR.y, x + width, BAR.y, r);
      ctx.closePath();
      ctx.fill();
    };
    const frame = (t) => {
      const index = Math.min(images.length - 1, Math.floor(t / step));
      const age = t - index * step;
      ctx.globalAlpha = 1;
      ctx.fillStyle = "#070a14";
      ctx.fillRect(0, 0, WIDTH, HEIGHT);
      card(index, 1);
      if (age > HOLD_MS && index + 1 < images.length) card(index + 1, (age - HOLD_MS) / FADE_MS);
      ctx.fillStyle = BAR.color;
      for (let k = 0; k < images.length; k += 1) {
        const x = BAR.x + k * (piece + BAR.gap);
        pill(x, piece, k < index ? BAR.on : BAR.off);
        if (k === index) pill(x, piece * Math.min(1, age / step), BAR.on);
      }
      ctx.globalAlpha = 1;
    };
    const loud = (t) => {
      if (gain) gain.gain.value = MUSIC_GAIN * Math.max(0, Math.min(1, t / MUSIC_IN_MS, (total - t) / MUSIC_OUT_MS));
    };
    frame(0);
    try {
      recorder.start();
      if (source) source.start();
    } catch (error) {
      quiet();
      throw error;
    }
    let last = performance.now();
    let t = 0;
    let failed = false;
    stopped.catch(() => {
      failed = true;
    });
    await new Promise((resolve) => {
      const tick = () => {
        const now = performance.now();
        t += Math.min(Math.max(now - last, 0), LATE_MS);
        last = now;
        frame(Math.min(t, total - 1));
        loud(Math.min(t, total));
        progress(Math.min(1, t / total));
        if (t < total && !failed) requestAnimationFrame(tick);
        else resolve();
      };
      requestAnimationFrame(tick);
    });
    if (!failed) await new Promise((resolve) => setTimeout(resolve, TAIL_MS));
    if (recorder.state !== "inactive") recorder.stop();
    try {
      await stopped;
    } finally {
      quiet();
    }
    const blob = new Blob(parts, { type: type.split(";")[0] });
    if (!blob.size) throw new Error("empty");
    return blob;
  };

  const hand = async (blob, name) => {
    const file = new File([blob], name, { type: blob.type });
    if (navigator.canShare && navigator.canShare({ files: [file] })) {
      try {
        await navigator.share({ files: [file] });
        return;
      } catch (error) {
        // Closed without sharing: done. Refused (the tap is too long ago after the
        // recording, or this kind of file): the download below.
        if (error && error.name === "AbortError") return;
      }
    }
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = name;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 10000);
  };

  const types = videoTypes();
  const soundTypes = videoTypes(SOUND_TYPES);
  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  for (const button of document.querySelectorAll("[data-yr-video]")) button.hidden = !types.length;
  // The switch only where a piece is named and this browser can record sound.
  const tune = (document.querySelector(".yr-cards") || document.body).getAttribute("data-music") || "";
  const canSound = Boolean(tune && types.length && soundTypes.length && AudioContextClass);
  for (const label of document.querySelectorAll("[data-yr-music-label]")) label.hidden = !canSound;

  document.addEventListener("click", async (event) => {
    const button = event.target instanceof Element ? event.target.closest("[data-yr-video]") : null;
    if (!button || !types.length) return;
    const box = document.querySelector(".yr-cards");
    if (!box) return;
    const before = button.textContent;
    const en = document.documentElement.lang === "en";
    button.disabled = true;
    button.textContent = en ? "one moment…" : "einen Moment…";
    // The sound's context has to be made in the tap itself (iOS), before anything waits.
    const wanted = document.querySelector("[data-yr-music]");
    let context = null;
    if (canSound && wanted && wanted.checked) {
      try {
        context = new AudioContextClass();
        if (context.state === "suspended") context.resume().catch(() => {});
      } catch {
        context = null;
      }
    }
    try {
      let sound = null;
      if (context) {
        try {
          sound = { context, buffer: await music(context, tune) };
          // A context that stays suspended (iOS may refuse) gives a track without sound,
          // and every kind would record in full before the silent try: so without.
          if (!(await running(context))) sound = null;
        } catch {
          sound = null; // no piece: a silent video
        }
      }
      const images = [];
      for (const svg of box.querySelectorAll("svg.yr-card")) {
        images.push(await still(svg, box.getAttribute("data-font"), false));
      }
      if (!images.length) throw new Error("no cards");
      let blob = null;
      let type = "";
      const say = (done) => {
        button.textContent = (en ? "recording " : "nimmt auf ") + Math.round(done * 100) + " %";
      };
      // With sound first; if no kind records it, the same video without.
      for (const [kinds, withSound] of sound ? [[soundTypes, sound], [types, null]] : [[types, null]]) {
        for (type of kinds) {
          try {
            blob = await record(images, type, say, withSound);
            break;
          } catch {
            // this kind did not work at this size: the next one
          }
        }
        if (blob) break;
      }
      if (!blob) throw new Error("no video");
      const name = `${box.getAttribute("data-file") || "allsky"}.${type.startsWith("video/mp4") ? "mp4" : "webm"}`;
      await hand(blob, name);
    } catch {
      button.textContent = en ? "did not work" : "hat nicht geklappt";
      await new Promise((resolve) => setTimeout(resolve, 2000));
    } finally {
      // One context for all tries (a new one after the tap would stay silent on iOS),
      // closed whatever happened.
      if (context) context.close().catch(() => {});
    }
    button.textContent = before;
    button.disabled = false;
  });

  document.addEventListener("click", async (event) => {
    const button = event.target instanceof Element ? event.target.closest("[data-yr-share]") : null;
    if (!button) return;
    const box = button.closest(".yr-cards");
    const svg = document.getElementById("yr-card-" + button.getAttribute("data-yr-share"));
    if (!box || !svg) return;
    const before = button.textContent;
    const en = document.documentElement.lang === "en";
    button.disabled = true;
    button.textContent = en ? "one moment…" : "einen Moment…";
    try {
      const blob = await render(svg, box.getAttribute("data-font"));
      const name = `${box.getAttribute("data-file") || "allsky"}-${svg.dataset.name}.png`;
      await hand(blob, name);
    } catch {
      button.textContent = en ? "did not work" : "hat nicht geklappt";
      setTimeout(() => {
        button.textContent = before;
      }, 2000);
      button.disabled = false;
      return;
    }
    button.textContent = before;
    button.disabled = false;
  });
})();
