# allskyhub

**English** · [Deutsch](README.de.md)

**An all-sky camera that just works.** Flash the image, switch it on, pair it with your
phone, done. No installer, no SSH, no FTP, no port forwarding. The camera captures the
night sky, finds meteors, aurora and lightning by itself and shows everything in the app
and on the hub.

<p align="center">
  <img src="app/store/play/en-US/screenshots/01-kameras.png" width="180" alt="App: my cameras">
  <img src="app/store/play/en-US/screenshots/03-nacht.png" width="180" alt="App: a night with keogram, star trails and meteors">
  <img src="app/store/play/en-US/screenshots/04-meteor.png" width="180" alt="App: a meteor">
  <img src="app/store/play/en-US/screenshots/05-himmel.png" width="180" alt="App: sky map">
</p>

<p align="center">
  <a href="https://play.google.com/store/apps/details?id=org.allskyhub.app">Android app (Google Play)</a> ·
  <a href="https://apps.apple.com/app/id6826841463">iPhone app (App Store)</a> ·
  <a href="https://allskyhub.org/sky/-IkuI-Udd6mM"><b>Live demo camera</b></a>
</p>

Cameras have been capturing every night since October 2026. Create an account on
[allskyhub.org](https://allskyhub.org) or run your own hub. Questions and ideas are welcome in
[Discussions](https://github.com/benhartwich/allskyhub/discussions).

[![The demo camera on the hub](docs/img/hub-en.jpg)](https://allskyhub.org/sky/-IkuI-Udd6mM)

## What it does

**Every night, by itself**
- Auto exposure and day/night switching, darks, hot pixels, flat field, sky mask, night
  white balance and denoising: good images without tuning
- Keogram, startrails, timelapse and a **Milky Way deep stack** at dawn
- "Tonight": cloud forecast, darkness and moon for your place
- A public page for your camera to share, if you want one

**Detections**
- Meteors and fireballs, aurora, lightning, noctilucent clouds
- Cloud cover and sky quality (SQM), satellites and aircraft (ADS-B) to tell trails apart
- Alerts by e-mail when something happens (push in the app to follow)

**Safe to leave alone**
- Outbound only: the camera connects to the hub, nothing is opened at home
- Keeps capturing when the internet is gone and catches up later
- Signed updates that roll back on their own if the new version doesn't run
- Watches the camera and tells you when it goes offline or has a problem

**For the observatory**
- ASCOM Alpaca, MQTT and Home Assistant, weather, rain and lightning sensors, dew heater

**Other cameras welcome**
- indi-allsky, Allsky and other software can join the network for shared measurements
  (e.g. fireball triangulation) without installing anything

## Get started

| You need | |
|---|---|
| Computer | Raspberry Pi 5 or 4 (2 GB RAM or more) |
| Camera | ZWO ASI678MC (tested); Raspberry Pi HQ camera (not yet tested) |
| Lens | all-sky fisheye, e.g. 1.55–2.5 mm |
| Network | Wi-Fi or Ethernet, no port forwarding |

1. Write the image from the [latest release](https://github.com/benhartwich/allskyhub/releases/latest) to a microSD card.
2. Switch the camera on and pair it in the app ([Android](https://play.google.com/store/apps/details?id=org.allskyhub.app), [iPhone](https://apps.apple.com/app/id6826841463)) or in the browser with a pairing code.
3. Done: live image, gallery and detections appear on the hub.

Full guide: **[docs/install.md](docs/install.md)**. You can also run your own hub.

## Links

- Website and hosted hub: [allskyhub.org](https://allskyhub.org)
- Specification: [docs/SPEC.md](docs/SPEC.md) · Roadmap: [docs/roadmap.md](docs/roadmap.md)
- Why this exists: [docs/research.md](docs/research.md)

## For developers

| Path | What | License |
|---|---|---|
| `agent/` | Camera agent on the Pi: capture, detection, products, local web UI | GPL-3.0-or-later |
| `packages/protocol`, `design`, `sky` | Device protocol, shared design, sky calculations | Apache-2.0 |
| `packages/detect`, `solve` | Detection and plate solving | GPL-3.0-or-later |
| `integrations/` | Home Assistant, Allsky module for SharedSky | see `REUSE.toml` |
| `server/` | Hub: pairing, live image, public pages, alerts | AGPL-3.0-or-later |
| `app/` | Android and iOS app (Flutter) | Apache-2.0 |
| `docs/` | Specification and documentation | CC-BY-4.0 |

Licensing follows [REUSE](https://reuse.software); see `REUSE.toml` and `LICENSES/`.

Try the agent without hardware: a simulated camera runs through dusk and switches to night mode.

```bash
uv sync
uv run allskyhub-agent --sim --lat 50.04 --lon 10.39 \
  run --frames 20 --data /tmp/allskyhub --start 2026-10-06T18:00:00+02:00
```

Checks:

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run pyright
uvx --from 'reuse[charset-normalizer]' reuse lint
```
