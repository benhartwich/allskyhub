// The year in review (year_review.html): a card as a 1080×1920 PNG, shared through the
// phone's share sheet where it can take files, else downloaded. The SVG is drawn as it
// is; its pictures and the font go in as data URLs, since an SVG drawn as an image loads
// nothing itself.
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

  const render = async (svg, font) => {
    const copy = svg.cloneNode(true);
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
    const canvas = document.createElement("canvas");
    canvas.width = 1080;
    canvas.height = 1920;
    canvas.getContext("2d").drawImage(image, 0, 0, 1080, 1920);
    return await new Promise((resolve) => canvas.toBlob(resolve, "image/png"));
  };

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
      const file = new File([blob], name, { type: "image/png" });
      if (navigator.canShare && navigator.canShare({ files: [file] })) {
        try {
          await navigator.share({ files: [file] });
        } catch {
          // closed without sharing
        }
      } else {
        const link = document.createElement("a");
        link.href = URL.createObjectURL(blob);
        link.download = name;
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 10000);
      }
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
