"""The picture viewer (static/lightbox.js) opens and closes: from 2026-11-27 to 2026-12-30 a
constant hid its close(), and no picture on the hub could be closed any more. Node runs the
script against a few stand-ins for the browser's objects."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import allskyhub_server

SCRIPT = Path(allskyhub_server.__file__).parent / "web" / "static" / "lightbox.js"
NODE = shutil.which("node")

HARNESS = r"""
const fs = require("node:fs");
class Node_ {
  constructor() {
    this.on = {}; this.dataset = {}; this.style = {}; this.children = {}; this.open = false;
    this.naturalWidth = this.naturalHeight = 100;
    const names = new Set();
    this.classList = {
      add: (...n) => n.forEach((x) => names.add(x)),
      remove: (...n) => n.forEach((x) => names.delete(x)),
      contains: (n) => names.has(n),
      toggle: (n, on = !names.has(n)) => (on ? names.add(n) : names.delete(n)),
    };
  }
  addEventListener(type, f) { (this.on[type] ??= []).push(f); }
  fire(type, more = {}) {
    const event = { target: this, button: 0, preventDefault() {}, ...more };
    for (const f of this.on[type] ?? []) f(event);
  }
  querySelector(q) { return (this.children[q] ??= new Node_()); }
  querySelectorAll() { return []; }
  setAttribute() {}
  removeAttribute() {}
  append() {}
  closest() { return null; }
  setPointerCapture() {}
  getBoundingClientRect() {
    return { left: 0, top: 200, right: 360, bottom: 560, width: 360, height: 360 };
  }
  showModal() { this.open = true; }
  close() { this.open = false; this.fire("close"); }
}
let box = null;
const page = new Node_();
page.documentElement = new Node_();
page.documentElement.lang = "de";
page.body = new Node_();
page.createElement = () => (box = new Node_());
globalThis.document = page;
globalThis.window = globalThis;
const win = new Node_();
globalThis.addEventListener = (type, f) => win.addEventListener(type, f);
globalThis.innerWidth = 360;
globalThis.innerHeight = 800;
let backs = 0;
globalThis.history = { pushState() {}, back() { backs++; } };
globalThis.location = { href: "http://hub.test/" };
(0, eval)(fs.readFileSync(process.argv[2], "utf8"));

const link = new Node_();
link.href = "http://hub.test/picture.jpg";
link.dataset.lightbox = "";
link.closest = () => link;
const button = new Node_();
button.dataset.lb = "close";
button.closest = () => button;
const ways = {
  button: () => box.fire("click", { target: button }),
  escape: () => box.fire("cancel"),
  back: () => win.fire("popstate"),
  beside: () => {
    const stage = box.querySelector(".lb-stage");
    stage.fire("click", { clientX: 180, clientY: 40 });
  },
};
const result = {};
for (const [name, act] of Object.entries(ways)) {
  page.fire("click", { target: link });
  const opened = box.open;
  try { act(); result[name] = [opened, box.open]; } catch (e) { result[name] = String(e); }
  box.open = false;
}
console.log(JSON.stringify(result));
"""


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_every_way_closes_the_viewer(tmp_path: Path) -> None:
    assert NODE is not None
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS)
    done = subprocess.run(
        [NODE, str(harness), str(SCRIPT)], capture_output=True, text=True, timeout=30, check=False
    )
    assert done.returncode == 0, done.stderr
    closed = [True, False]  # open after the click on the picture, closed after the way out
    assert json.loads(done.stdout) == {
        "button": closed, "escape": closed, "back": closed, "beside": closed,
    }  # fmt: skip
