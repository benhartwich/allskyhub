# Roadmap

What is done and what comes next, in order. Each item becomes one small PR based on `main`;
PRs are merged as soon as CI is green. Owners: **agent** = camera agent, protocol, image
(session "allsky" on the test Pi); **hub** = server and app (session "allskyhub" on
postkasten.cloud). Changes to `packages/protocol` and `docs/SPEC.md` have one owner per PR.

## Done (October 2026)

- M0 core: protocol, sun, day/night, auto exposure, storage, simulated camera.
- M1 cameras: ZWO (tested on an ASI678MC), Raspberry Pi cameras via rpicam-still (only
  tested with a fake), local web UI with focus helper.
- M2 hub: pairing, device API, live and latest image, frame archive, invitations only,
  imprint and privacy policy; live at https://allskyhub.org.
- M3 app (Android first): pairing without typing, setup Wi-Fi, location and time zone,
  camera status, gallery, night products.
- M4 products: keogram, startrails, timelapse; announced and uploaded to the hub.
- M5 part 1: Raspberry Pi image (Pi 4/5) built in CI.

## Next

| # | Item | Owner | Notes |
|---|---|---|---|
| 1 | ~~Meteor detection → `event` (meteor) with image~~ done (v1) | agent | aircraft/satellite great-circle filter and star veto need the fisheye calibration (#8) |
| 2 | ~~`set_settings` command~~ done | agent + hub | agent, hub API, web and app screen |
| 3 | ~~Free-space retention (keep ≥ 10 % free)~~ done | agent | |
| 4 | ~~Wi-Fi country from the app~~ done | agent | root path unit in the image |
| 5 | ~~Lightning, sky quality and night cloud cover (`status.sky`), aurora~~ done; NLC done in #8 | agent | ports of the existing Allsky modules; NLC needs the sunward band, i.e. the image orientation from #8, and the module only found false alarms at 48° N without it; lightning v1 detects only, a short "storm exposure" comes later; day cloud cover needs a method that works without an IR cut filter |
| 6 | ~~Push notifications (FCM)~~ done | hub | events, offline, problems, aurora, summary, clear night; the same notices also go by e-mail (#15) |
| 7 | ~~Signed agent updates with rollback (M5 part 2)~~ done | agent | port of myboxi's updater; needs the signing keys (docs/updates.md) before cameras go out |
| 8 | ~~Hot pixels without darks, sky mask, plate-solve orientation, event azimuths, NLC, aurora pole sector~~ (all done) | agent | |
| 9 | ~~Public sky page per camera~~ | hub | done: opt-in, random link, web + app API |
| 10 | ~~Self-service account: change password, delete account~~ | hub | done: web UI, app API and app |
| 11 | ~~Hub backups: database dump~~ | hub | daily dump done; the external rsync of /var/lib/allskyhub-server is Benjamin's |
| 12 | ~~Hub monitoring: health check, disk space, certificate, backup age~~ | hub | done (ntfy topic from Benjamin); camera offline is push (#6) |
| 13 | ~~Web UI: gallery and night products like in the app~~ | hub | done |
| 14 | ~~App: "Standort ändern" and camera settings via `set_settings`~~ | hub | done |
| 15 | ~~E-mail from the hub~~ done | hub | Mailcow on postkasten.cloud as no-reply@allskyhub.org: invitations, password reset, offline after 6 h, and on request all notices but single detections (problems, aurora, morning summary, clear night ahead, telescope unsafe) |
| 16 | ~~Public sky page like astronomy.garden, manageable on the hub and on the camera~~ done | hub + agent | sections, profile, `GET/PUT /device/v1/public`, loop, nights, events, sky charts, aurora, Kp, map, widget, Atom feed, lightbox, constellation overlay (H1), the camera's local editor (L10) |
| 17 | ~~Own domain for a public page~~ done | hub | CNAME check, Let's Encrypt via certbot standalone (nginx stopped for seconds, Benjamin agreed), root helper `deploy/domains/` |

## Local web portal (agent)

Benjamin, 2026-10-12: today the local UI (SPEC §7) shows only the live image and the
focus helper. It should do on the camera what the Allsky WebUI does, adapted to
allskyhub: everything works offline on the local network, and anything that is also in
the hub stays in step with it. The local work comes first; the Flutter app follows after
it. Order, except that L7 (camera settings) comes right after L1 because Benjamin misses
them most:

| # | Item | Owner | Notes |
|---|---|---|---|
| L1 | ✅ Local login: hub SSO + offline code | agent + hub | spec PR by the hub session; until then lighttpd basic auth on the test Pi. Done: #84, #85 (SSO via the hub and offline code); the test Pi's basic auth is gone |
| L2 | ✅ `packages/design` + layout with navigation (Live, Archive, Events, Sky, Settings, System), mobile-first, German/English | agent + hub | tokens from #76; red night mode so the screen does not ruin dark adaptation. Done: #113 |
| L3 | ✅ Live: image with zoom/fullscreen, frame data (time, exposure, gain, sensor °C, sun elevation, day/night), loop of the last hour | agent | Allsky "Live View". Done: #103, #113 |
| L4 | ✅ Archive: list of nights, image grid with thumbnails, lightbox, download; keogram, startrails, timelapse player per night | agent | Allsky "Images"; data in `ImageStore`, products from `products/build.py`. Done: #103, #113 |
| L5 | ✅ Events: meteors, aurora, lightning, NLC with image, time, azimuth; filter by type and night | agent | Allsky "Meteors" and the own modules; data from `detect/events.py`. Done: #103, #113 |
| L6 | ✅ Sky: charts per night for sky quality (SQM/Bortle), cloud cover, exposure/gain, sensor temperature | agent | Allsky "Charts"; `status.sky` history. Done: #103, #113 |
| L7 | ✅ Camera settings: location (map), time zone, day/night delay, exposure and gain limits, white balance, flip/rotation, JPEG quality | agent | Allsky "Allsky Settings" reduced to what the agent uses; extends `AgentSettings`, same validation as `set_settings`, the hub sees changes in `status`. Done: #113 and the portal round 2 (labels, targets, day capture, flip/rotate) |
| L8 | ✅ Detection and image setup: detectors on/off and sensitivity, sky-mask editor, orientation check (north, plate-solve result) | agent | replaces Allsky's module manager; no free-form modules. Done: detector levels in the settings schema (hub shows them too), drawn exclude/include areas, horizon and compass from the plate solve over the live image |
| L9 | ✅ Night products: which ones, timelapse fps/quality, retention | agent | settings `product_keogram/startrails/timelapse`, `timelapse_fps`, `timelapse_quality` (CRF 28/23/19), `keep_days`; the import takes over Allsky's `daystokeep` |
| L10 | ✅ Public page management (`GET/PUT /device/v1/public`) | agent + hub | read-only (last known state) when the hub is unreachable |
| L11 | ✅ Overlay: on/off and fields (time, exposure, temperature, stars/constellations) | agent | simple version of the Allsky overlay editor; Benjamin, 2026-10-12: drawn over the image when shown, never burned into the stored frames. Done: time, exposure/gain/sensor, sun, cardinal points over the live image, per-browser switches, download with overlay. Constellations from the shared `packages/sky`, the same drawing as the hub |
| L12 | ✅ System: CPU temperature/load, RAM, disk, uptime, camera, hub connection; restart agent, reboot, shut down | agent | Allsky "System"; reboot/power-off via logind, allowed to the agent's user by `image/files/etc/polkit-1/rules.d/51-allskyhub-power.rules`; Pi power warnings from `vcgencmd get_throttled` |
| L13 | ✅ Network: Wi-Fi status and change, LAN info | agent | setup-mode code exists; off with `--network none`; status read-only everywhere (`ip -j`, `nmcli`), switching only where the agent manages the network, SPEC §7.1 |
| L14 | ✅ Updates: version, channel, check/install, rollback | agent | updater from #7; requests `now`/`rollback` through `allskyhub-updater.path` (SPEC §8); the channel stays the image's manifest URL |
| L15 | ✅ Logs and support: agent journal, download a support bundle; backup/restore of settings | agent | Allsky "Support"; the agent keeps its last 2000 log lines itself (no journal rights), support ZIP without keys, sessions or images, backup = settings + drawn mask areas |
| L16 | ✅ N.I.N.A. integration: an ASCOM Alpaca server on the camera (discovery on UDP 32227, SafetyMonitor/0 with IsSafe from cloud cover, SQM, rain/lightning, stale data = unsafe; ObservingConditions/0 with cloudcover, skyquality), so NINA, SGP and Voyager connect without a plugin and "Loop while safe" works; optionally read NINA's Advanced API (host) and relay its state to the hub (C15) | agent | Benjamin, 2026-10-12; see Touch-N-Stars (GPL-3.0) and bortle.eu, which already reads NINA; needs a SPEC section. Done: Alpaca server (SafetyMonitor/ObservingConditions, discovery IPv4 + IPv6), settings `alpaca_*`, `safe_*`, `nina_url`, N.I.N.A. relay to `status.observatory`. ConformU 4.5.0 passes both devices (conformance and Alpaca protocol, 2026-10-13). No `nina_api_key`: the Advanced API has no authentication (Benjamin, 2026-10-13) |
| L17 | ✅ Watchdog on the camera: systemd watchdog for the agent, the Pi's hardware watchdog, reset the USB camera when no frames come, reboot when the local network (gateway, DNS) has been unreachable for hours, never just because the hub is down | agent | Benjamin, 2026-10-12; capture never depends on the hub (rule 1), so reboots only for local faults; SPEC §8.1: heartbeat (`WatchdogSec`), root check every 5 min (restart → USB reset → reboot, network 3 h), hardware watchdog 15 s |
| L18 | ✅ Import an existing Allsky installation: settings (location, camera, lens, owner, place → settings and public profile), all nights from `images/<date>/` with frame metadata from Allsky's database (`allsky_image`) or else from the file name, keogram, star trails and timelapse as night products, and the detections of Benjamin's own modules (meteors, aurora, lightning, NLC) as events. Hard links on the same disk (no copy, 35 GB on the test Pi), a dry run that shows what would come over, resumable. How the hub learns about old nights (today only the newest night's products are announced, SPEC §6.7) needs a SPEC note. Later the same for indi-allsky | agent | Benjamin, 2026-10-12: switching must not lose years of pictures. Done: images, products, meteors, sky log, lightning (with storms), aurora and NLC episodes from Benjamin's modules (2026-10-13). indi-allsky (`import-indi-allsky`, 2026-10-13): location, JPEG images with metadata from its database, keograms, star trails and H.264 timelapses (night and day); not its Hough-line detections (no meteor/plane distinction), its uncalibrated jSQM, PNG/TIFF images or WebM timelapses |
| L19 | ✅ Bad frames: mark frames that are too dark or too bright and leave them out of products, loop and grids | agent | Benjamin, 2026-10-13, from the feature comparison (Allsky "remove bad images"): mark, never delete; SPEC §4.9. Blur and dew stay with C12. Done: `FrameInfo.bad`, settings `bad_frames`, `bad_dark_pct`, `bad_bright_pct`; the hub hides them too |
| L20 | ✅ Moon mode: shorter night exposure and lower gain while a bright moon is up, so the sky does not burn out | agent | Benjamin, 2026-10-13 (indi-allsky "moon mode"): a lower target brightness, no own limits; SPEC §4.3; moon from `packages/sky`. Done: setting `moon_mode` (default on) |
| L21 | ✅ More products: day timelapse, a short "mini" timelapse of the last hour for the live page, keolapse (keogram over many nights) | agent | Benjamin, 2026-10-13: day timelapse and keolapse on, day keogram and mini timelapse off by default; SPEC §5.2, §5.4. Done: `product_day_timelapse`, `product_day_keogram`, `product_mini_timelapse`, keolapse in the archive; day products go to the hub once a hub that skips unknown product kinds (#163) runs |
| L22 | ✅ Cloud cover by day: estimate cloud cover from daytime frames (sky colour) so the charts and the hub have it around the clock | agent | Benjamin, 2026-10-13; today cloud cover comes from star counts and is night-only; SPEC §6.3. Blue/red fails without an IR cut filter: the method is tested on real day frames first (Benjamin, 2026-10-13); saturation against the camera's own threshold, studied on 2546 day frames (Benjamin, 2026-10-17). Done: #288 |
| L23 | ✅ MQTT: publish status, sky values and detections to a local broker (Home Assistant discovery) | agent | Benjamin, 2026-10-13 (indi-allsky, Allsky module); off by default, settings for broker, user, password (`write_only`), topic prefix; SPEC §7.7. Done: own MQTT 3.1.1 publisher, no new dependency; the first `write_only` setting (`mqtt_password`) |
| L24 | ✅ HTTPS for the local portal: a self-signed certificate made on first boot, optionally the user's own | agent | Benjamin, 2026-10-13 (indi-allsky); off by default (Benjamin, 2026-10-13); SPEC §7.6. Done: setting `https`, port 8443, own certificate upload on the system page |
| L25 | ✅ Trail verdicts: keep every streak, say from the trail why it is not a meteor (moving, great circle, blinking, fragments, star, star trail, glare, edge glow, repeat) and label it automatically | agent | Benjamin, 2026-10-13: like his Allsky modules Meteor Detection and Sky Traffic; mark, never delete; all checks label (no shadow mode); SPEC §6.4 Trail verdicts. Done: #207 (agent), #208 (hub) |
| L26 | Transparency: per sky cell how much the sky dims the stars, in magnitudes against the camera's clearest nights (`status.sky.transparency_map`, `transparency`) | agent | proposal 2026-10-14: haze and thin cirrus that the star count misses; for N.I.N.A. (L16) and the hub's nowcast. Test on the Pi's frames: on the clear night 20261012 all 440 catalogue stars to mag 5 were measurable with 0.43 mag scatter, the low band 0.3 mag dimmer from airmass; on overcast frames 30 % had no flux; SPEC §6.3 |
| L27 | New star: a nova or bright comet, a new point of light fixed among the stars (`transient` event) | agent | proposal 2026-10-14: needs L26 for magnitudes; vetoed by Hipparcos to mag 7, bright variables, planets and moon; 10 frames over 20 min; SPEC §6.4 Transients |
| L28 | ✅ Original frame for every event: the whole frame next to the zoomed picture, its window outlined; on the camera and kept on the hub | agent + hub | Benjamin, 2026-10-15; SPEC §6.4 Original frame, §6.5 `upload_event` `original` |
| L29 | ✅ "Überflüge": satellites and aircraft of the night in their own list, named where the hub knows them, counted in the night summary | agent + hub | Benjamin, 2026-10-15; SPEC §6.4 Overflights |
| L30 | ✅ Weather sensor and dew heater: BME280 (temperature, humidity, pressure, dew point) and the housing's dome heater on a GPIO pin, automatic by dew point | agent | Benjamin, 2026-10-15 (Daniel Nimmervoll's housing; idea from VIGILIS AllSky); SPEC §7.11 |
| L31 | ✅ Lightning sensor AS3935: hears strikes up to 40 km, confirms the camera's flashes on the spot, makes Alpaca unsafe | agent | Benjamin, 2026-10-15 (idea from VIGILIS AllSky; flashes from a neighbour's lamp); SPEC §7.12 |
| L32 | ✅ Startrails without light flashes: frames lit up for one exposure by a lamp near the camera stay out of the startrails | agent | Benjamin, 2026-10-15 (idea from VIGILIS AllSky's clean startrail); SPEC §5.2 |
| L33 | ✅ System steps by the updater: what a feature needs beyond the venv (today I²C, groups for the sensors) also on cameras flashed before it | agent | Benjamin, 2026-10-17 (OTA cameras had no I²C for L30/L31); SPEC §8 System steps; done (#280: `update/system.py`, called by the installer) |
| L34 | ✅ First steps: the live page shows what the new camera still lacks (frames, sky mask, north) until it is all green; the camera check goes to the hub in `status.checks` for a setup card | agent + hub | Benjamin, 2026-10-17; SPEC §7 Camera check, §6.3 `checks`; done (agent #283 `web/check.py`, hub #285 setup card from `status.checks`) |
| L35 | ✅ Light source check: a lamp near the camera (same place, its own colour) is labelled "Lichtquelle in der Nähe" instead of becoming a thunderstorm | agent | Benjamin, 2026-10-17 (a neighbour's motion-sensor light); SPEC §6.4 Light source check; label only by default |
| L36 | ✅ Star size (HFR) for focusing and as a sky value: focus mode shows the HFR in the centre and toward the edge with its course, `status.sky.hfr` every night frame | agent | Benjamin, 2026-11-15, idea from Zenivo (MIT); SPEC §6.3, §7. No motor focus: the curated lenses are focused by hand. Rain and drops on the dome follow once real rain nights are collected |
| L37 | ✅ Sky brightness map: mag/arcsec² per sky cell (16 directions × 3 heights), so light domes show with direction and strength; on the hub as a night map of clear, moonless frames, compared over the years and as a layer in the app | agent + hub | Benjamin, 2026-11-21, after Vigilis' SQM heat map (luminance only, "not physically accurate"); `status.sky.brightness_map`, SPEC §6.3. Agent: linear values, twilight flat (else lens-model solid angle), each cell anchored to the frame's `sqm_mag` (review allsky 2026-11-21). Hub: `sky_sample.brightness_map`, per night the median per cell over frames whose `cloud_map` cell is below 0.1 and with the moon below the horizon, a polar chart on the camera and public page next to "Himmel im Vergleich", app layer over the image. Later with the photometric reference of L26 instead of the `sqm_mag` zero point. Done: #497–#502, heat map #546/#549/#552; nightly and monthly maps, the comparison over the years is still open |

Not ported on purpose: the free-form module manager and file editor (fixed detectors
instead), the website upload/remote server (the hub and its public page do that).

## Cloud features (hub)

Benjamin, 2026-10-12: all of them, built one after another once the local login (L1) has its
hub side. Push goes through Firebase; the same messages also show on the web.

| # | Item | Owner | Notes |
|---|---|---|---|
| C1 | ~~"Heute Nacht": observing window from a cloud forecast (DWD MOSMIX, NOAA GFS; Open-Meteo until 2026-12, its free API is non-commercial only), astronomical twilight and the moon (phase, rise, set), on the camera page, public page and app; evening push~~ done | hub | own sun/moon code (Meeus, low precision), no new dependency |
| C2 | ~~Aurora alarm that looks: push when Kp reaches the camera's latitude threshold **and** the camera reports a clear sky~~ done | hub | Kp from #16, cloud cover from `status.sky` |
| C3 | ~~Morning summary per camera: meteors, clear hours, best sky brightness, the night's best picture; push, later e-mail (#15)~~ done | hub | |
| C4 | ~~Meteor triangulation: the same meteor seen by two oriented cameras gives its path, height and radiant~~ done | hub | needs `azimuth_deg`/`altitude_deg` of both ends from the agent (SPEC change) |
| C5 | ~~Map of all public cameras~~ done | hub | coordinates rounded as on the public page, only where the owner shows them |
| C6 | ~~Satellite passes (ISS, bright satellites) as a forecast~~ done; naming satellite trails among the meteors is H6 | hub | TLE from CelesTrak, SGP4; the pass forecast only covers ISS, Tiangong and Hubble |
| C7 | ~~Statistics per month and year: clear nights, sky brightness, meteors per shower~~ done | hub | from `sky_sample` and `event` |
| C8 | ~~Timelapse over a chosen period and monthly keograms from the archive~~ done | hub | thumbnails only, ffmpeg on the hub |
| C9 | ~~Embeddable widget and image feed for own websites, RSS/Atom for detections~~ done | hub | per public page |
| C10 | ~~Share a camera with family or a club (roles: viewer, admin)~~ done | hub | |
| C11 | ~~Export for science: meteors for IMO/GMN, prefilled fireball reports, sky brightness for Globe at Night~~ done | hub | |
| C12 | ~~Maintenance hints: dew or dirt on the dome, recognised from the pictures~~ done | hub | |
| C13 | ~~Aurora map (NOAA OVATION) on the public page~~ done | hub | |
| C14 | ~~Camera monitoring with escalation: push after 30 min offline (exists), e-mail after a few hours (#15); "online but no new pictures", disk almost full, sensor or CPU too hot, clock not synchronised, camera missing; daily health line on the camera page~~ done | hub | Benjamin: what other projects do not do; the camera's own watchdog is L17 |
| C15 | ~~N.I.N.A. on the hub: show what the telescope is imaging (target, sequence progress, last image) next to the sky, push when the sky turns unsafe~~ done (hub side; the data comes with L16) | hub | data relayed by the agent (L16); opt-in, NINA is LAN-only |

## Hub, also done (October 2026)

- Measurement viewer: scientific charts (uPlot) with twilight bands, sun and moon, log
  exposure, linked zoom, CSV/PNG export, nights of a year; on the camera, night and
  public pages.
- Lightbox for all photos (zoom, pinch, swipe through a night).
- Admin page `/admin`: running version, new commits and their CI, deploy by button
  (root helper `deploy/admin/`), mail test, disk.
- `/healthz` reports the running commit.

## Hub, next

| # | Item | Owner | Notes |
|---|---|---|---|
| H1 | ~~Constellation lines, names and N/E/S/W over the live image on the public page~~ done | hub (+ agent: lens model in status) | lens in `status.orientation` (SPEC §4.8, §6.3), #135; shared drawing in `packages/sky` (#142) |
| H2 | ~~Flutter app catches up with the web: charts, lightbox, sharing, statistics, "Heute Nacht", exports, e-mail notification switches~~ done | hub | done 2026-10 (in parallel with the local work) |
| H3 | ✅ Aircraft from ADS-B: label planes in the live image and drop their trails from meteor detections | hub + agent | Benjamin, 2026-10-13 (indi-allsky ADS-B): adsb.lol on the hub plus, optionally, the owner's own receiver on the camera (`adsb_url`); a match is an automatic label false_positive/aircraft, never a deletion; SPEC §7.8 |
| H4 | "Ziel frei?": is a chosen object (or a sky area) clear now and in the next hours, from the camera's cloud map and the forecast; light-pollution map next to it | hub | Benjamin, 2026-10-13; from the roadmap brainstorm 2026-09-26. Done: planets and Messier, height, darkness, moon and forecast per hour, the camera's overall cloud cover now (web and app); light-pollution view on the camera map from the cameras' own SQM (Benjamin, 2026-10-13). Also done: the cell of the camera's cloud map (SPEC §6.3 `cloud_map`) in the object's direction |
| H5 | Upload the night's timelapse to YouTube and post detections to Discord | hub | Benjamin, 2026-10-13 (indi-allsky/Allsky); the owner connects the accounts on the hub, never on the camera. Done: Discord (webhook per camera, web and app). YouTube: built (camera page, devices/youtube.py); on once Benjamin uploads the OAuth client on the admin page |
| H6 | ✅ Satellites among the meteors: name them from CelesTrak (SGP4, sunlit), ISS and Tiangong by name, automatic label | hub | Benjamin, 2026-10-13: on the hub, not on the camera; SPEC §7.9 |
| H7 | New star confirmed by the network: a `transient` (L27) seen by a second camera within 0.5° the same night is confirmed; push and a map of who saw it only when confirmed, or when the owner marks it | hub | proposal 2026-10-14; compare with known novae and comets (e.g. TNS/MPC) before calling it new |
| H8 | ✅ Lightning cross-check with Meteosat's Lightning Imager: a "storm" without satellite flashes within 400 km is labelled a false alarm | hub | Benjamin, 2026-10-15 (storms on calm October nights from light near the camera); SPEC §7.10; needs a free EUMETSAT account. Built: LI-2-LFL (EO:EUM:DAT:0691) every 10 min, 48 h of flashes over Europe, coverage per product, storm labels; off until key and secret are set |
| H9 | Aircraft by day: which planes crossed the sky, from ADS-B, without image detection | hub | Benjamin, 2026-10-15; SPEC §7.8 "By day" (approved 2026-10-17); built: devices/day_aircraft.py, "Am Tag" on the Überflüge page |

## Network features (hub)

Benjamin, 2026-10-14: "Mach alles", Firebase last. What a single camera cannot do.

| # | Item | Owner | Notes |
|---|---|---|---|
| N1 | Fireball alarm with a fall area | hub | done: a triangulated meteor ending below 35 km gives a rough fall strip (no speed, no wind; since 2026-11-05 all cameras of a meteor are solved together, with the ends' error from their plate solves, which widens the strip), an alarm once per meteor to the cameras' owners and network members within 300 km (`notify_fireball`), public list `/feuerkugeln` when both cameras are in the network |
| N1b | Fireballs matched with the Global Meteor Network | hub | done (2026-11-05): every 6 h GMN's trajectory summaries of today and yesterday (CC BY 4.0, credited on the page) are matched with our meteors by time and path; the event and fireball pages show GMN's speed, shower and orbit (`devices/gmn.py`) |
| N1c | Fireball track from the stars around it | agent (allsky), hub | SPEC §4.8 local fit, §6.4 `track`/`track_rms_deg` (approved 2026-11-05). First two weeks a trial: cameras send the fields, the hub keeps using the ends until the thresholds were checked on real frames (Benjamin's camera) |
| N1d | Strewn field with the winds aloft | hub | done (2026-11-05): for a fireball ending below 35 km NOAA GFS winds (0.25°, up to 1 hPa, public domain) above the end of the glow, every 30 min until found; dark flight of 10 g–10 kg stony spheres at 2.5 and 4 km/s with drag and wind gives the landing places and the field on the map (`devices/winds.py`, `devices/dark_flight.py`) |
| N9 | SharedSky: cameras with other software join the network (SPEC §10) | hub | §10.1–10.7 done: stations, `connect/v1`, indi-allsky's SyncAPI, orientation by the hub (#390), stations by their image address with the admin check (§10.7, #399/#401/#530), the hub's own meteor detection as a trial (`station_detect.py`, #399), the pages "Kamera verbinden" (`/stationen/neu`) and `/entwickler/connect` in German and English (#399/#407), `/cameras/<station>` sends the owner to `/stationen/<id>` and is 404 for others. The Allsky module is `integrations/allsky_sharedsky` (2026-11-09, to be offered to the AllskyTeam's module repository). Open: a `PUT /station` during a solve can lose one `last_status` change (row lock or a JSONB partial update); pairing stations for meteors waits for the N9b trial review |
| N9b | Meteors of stations in joint trajectories | hub | Benjamin, 2026-11-05: station meteors (`trial: true`, from the hub's own detection) count for showers and the night only. Two weeks after the first stations are connected, look at the hits with Benjamin (real or not, how many would have paired); if they are good, let them pair, else sharpen the detection first |
| N2 | Aurora network: a real aurora event from a camera further north alerts clear-sky users | hub | done: an aurora event (SPEC §6.4) of an oriented network camera with `peak_index` ≥ 5 alerts owners with `notify_aurora` whose camera is within 800 km, at most 2° further poleward, clear and dark, without its own aurora event; shares the 6 h quiet time with the Kp alarm |
| N3 | Live meteor showers: radiant and hourly rate from all cameras, public page | hub | done (#234): `/meteorstroeme`, active showers from the IMO list, meteors per hour and clear network camera, apparent radiant from triangulated network pairs |
| N4 | Cloud nowcast from neighbouring cameras' `cloud_map` and the wind | hub | done (#235): wind at 700 hPa from NOAA GFS (Open-Meteo until 2026-12), the own map's upwind sector and network cameras upwind, "Die nächste Stunde" on the camera page and in the app; a push "es klart auf" once real nights show how reliable it is |
| N5 | Light-pollution trend over the years from the cameras' SQM | hub | done (#236): monthly median of clear moonless nights, Theil–Sen trend per year, statistics page and app |
| N6 | App: home-screen widget, AR sky view | hub | done: Android widget with a read-only key (#237), sky view "Himmel" from the phone's sensors (#238), iPhone widget for home and lock screen (`app/ios/SkyWidget`, WidgetKit) |
| N11 | Sky calendar to subscribe to: showers, eclipses, moon and planets, on request passes, clear nights and aurora, for a place and without an account | hub | Benjamin, 2026-12-23. Done: `/kalender` and `/kalender.ics`, the same events as the app's calendar (`api/app_sky.py`) |
| N12 | Notification rules of one's own: in the evening from the forecast or at once from the camera's measurements, with conditions for clear hours, moon, an object's altitude and the measured darkness; push, e-mail or an own address (ntfy, Home Assistant) | hub | Benjamin, 2026-12-23 (draft approved). Done: `/account/regeln`, `push/rules.py`, `push/webhook.py`, and the app (`api/app_rules.py`, `notify_rules_screen.dart`) |
| N13 | Night archive: every night in a year's calendar, filters (clear, no bright moon, many meteors, aurora, especially dark, favourites, with a note), stars that keep a night's keogram, star trails, timelapse and best frame for good (50 per camera), private notes, a whole night as a ZIP | hub | Benjamin, 2026-12-23 (draft approved). Done: `/cameras/<id>/gallery`, `devices/night_archive.py`, and the app (`api/app_archive.py`, `night_archive_screen.dart`; the ZIP is on the web only) |
| N14 | Television: `/tv` shows a code, entered on the phone; then a round of live image, the last good night's timelapse and star trails, and tonight's outlook, by the time of day; new meteors and aurora large for a moment; red light; own and shared cameras | hub | Benjamin, 2026-12-26 (draft approved). Done: the browser page (`devices/tv.py`, `web/routes_tv.py`, `/tv/verbinden`). Tried on a Samsung (Tizen 9): full screen with the first OK, films with a key in the address (its player sends no cookies), a fresh live image every minute while watched. Next: Android TV, then Apple TV; later public cameras |
| N7 | Paid tier "Plus": 90 days of full images, a year of thumbnails and night products; Paddle, 4.99 €/month or 49 €/year, first month free | hub | built: Plus retention, admin gift, trial month, Paddle checkout and webhooks, terms (AGB). No S3: Benjamin, 2026-12-04, the archive stays on the hub's local block storage (`/srv/allskyhub-img`; enlarge it at netcup, then grow the file system on the /admin "Bildspeicher" card). Open: go-live, the hub has no Paddle keys yet, so checkout stays off |
| N8 | Go-live: "Zugang beantragen" instead of open sign-up, parts list with Daniel Nimmervoll's housing, first steps for new accounts | hub | Benjamin, 2026-10-15: requests like on portal.eu, admins invite or decline; `/zugang`, `/hardware`, `/start` |
| N10 | Cloud height from camera pairs: two oriented network cameras a few km apart see the same cloud feature in different directions; triangulated like meteor pairs, a cloud base height per direction, on the camera page, public page and app | hub | Benjamin, 2026-12-03, after Allsky discussion #5733 (cloud height with a laser pointer). Needs matching cloud features in both frames taken at about the same time (`cloud_map` cells are too coarse; small image patches around bright cloud edges, compared after projecting both frames to the sky with their plate solves), cameras 2–30 km apart; check first on two real cameras how often there is a usable pair and how precise the height is. Trial for admins (2026-12-03): `devices/cloud_height.py` (both frames projected onto one plane, patches searched along the baseline, wind from two frames of one camera, the lowest layer of matching heights), tries every 30 min with the next two full frames of both cameras, page `/admin/wolken`; camera page, public page and app after looking at the results with Benjamin |

## From the research pass (2026-12-04)

Benjamin, 2026-12-04, from a research pass over indi-allsky, Allsky, RMS and others in the
last 3–6 months: "1, 2, 3, 5, 6 (sehr interessant!), 7, 8, 9 (sehr relevant)". Left out:
the ESP32 display and OBS. Order: R9 first (it improves the network's results), then R1
and R2 (safety, Alpaca), R6, R8, R3, R5, R7, interleaved with L27/H7. Each needs its SPEC
text in its PR; the app part comes in the same or a follow-up PR.

| # | Item | Owner | Notes |
|---|---|---|---|
| R9 | Lens refit over several nights: the stars of one clear frame a night matched from the orientation, the lens fitted to the pairs of the last 7 nights at once; a camera that moved starts again | agent + hub | after RMS #1154/#1158; keeps triangulation, fireball and fall-area accuracy as housings settle. App: a calibration-quality line ("Linse über N Nächte angepasst"); SPEC §4.8 lens refit, §6.3 `orientation.nights` |
| R1 | Rain on the dome from the image, optional cheap rain sensor (FC-37 and the like) | agent + hub | AllskyTeam `allsky_raindetector`, indi-allsky #2800, Zenivo; closes the Alpaca SafetyMonitor's rain rule and ObservingConditions `rainrate`, and the dew heater's logic. App: rain status on the camera screen; the notice by e-mail through the Notifier (honouring `notify_by_mail`) until push (#6) is on |
| R2 | Local weather station and sky temperature: Ecowitt local API, Tempest UDP, MLX90614 IR sky temperature (a cloud signal independent of the moon) | agent + hub | indi-allsky #3390/#3352, Lunatico; fills ObservingConditions wind, rainrate, skytemperature. App: weather values on the camera screen |
| R6 | De-rotated deep stack: a Milky Way image per night or month, stacked with the stars aligned by the plate solve | agent + hub | BluffSky; Benjamin: "sehr interessant". App: gallery and sharing. Also a basis for L27 |
| R8 | Night-image denoising for the Pi (wavelet, bilateral, median), off/low/high | agent | indi-allsky #2759/#2774. App: shows the setting |
| R3 | ✅ Home Assistant without MQTT: a HACS custom integration with a camera entity (live image, keogram, startrails) and sensors through the hub API with a read-only key | hub | indi-allsky's HA core integration (#3239, #3043), Allsky D#5717. App: show or create the key for HA. Done: #582 (`integrations/home_assistant/`, read-only widget key). Since 2026-12-04 in its own repo for HACS: benhartwich/allskyhub-homeassistant (Benjamin: "Ja") |
| R5 | ✅ Telescope position on the live image, from Alpaca Telescope or the N.I.N.A. data already relayed (L16/C15), drawn with the lens | agent + hub | allsky-modules #425, allsky360, caelum. App: the marker in the live view. Done: `status.observatory.mount`, setting `telescope_alpaca_url`, crosshair on the camera page and in the app (SPEC §7.5, Benjamin 2026-12-04) |
| R7 | ✅ Panorama mini-timelapse (unwrapped horizon, moving crop) and the "Starogram" (startrail video with an animated keogram) | agent + hub | indi-allsky #3065, Vigilis. App: play and share. Done: #583, `panorama.mp4` and `starogram.mp4`, both off by default (SPEC §5.2) |

## Security (review 2026-10-13)

Read-only reviews of hub and camera by the hub session; the camera points were checked
again in the code. Benjamin decided the open questions on 2026-10-13.

| # | Item | Owner | Notes |
|---|---|---|---|
| S1 | ✅ Local UI: refuse cross-site POSTs, no framing; Host allow-list against DNS rebinding with the setting `local_hostnames` | agent | Origin check, X-Frame-Options: #204; Host list: SPEC §7.4. Done: #204, #210 |
| S2 | ✅ Setup network with WPA2 and a per-camera setup key (QR label, file on the boot partition), `hub_url` https only | agent + hub (app) | SPEC §7.1; the app scans the Wi-Fi QR code. Done: #214 (agent, image), #212 (app) |
| S3 | ✅ MQTT password deleted when the broker changes; MQTT, N.I.N.A. and ADS-B addresses owner-only on the hub | agent + hub | SPEC §7.7; hub part in #202. Done: #210 (agent), #202 (hub) |
| S4 | ✅ Release pipeline before update keys exist: protected environment with a reviewer, tag must be on `main`, actions pinned by SHA; key revocation | agent | #206; revocation with `keys.json`, signed by the emergency key (SPEC §8 Key revocation) |
| S5 | ✅ Root tools never write through links in the agent's folder | agent | #204 |
| S6 | ✅ Offline code: tries counted before Argon2, one at a time, parameters capped | agent | #204; caps in SPEC §6.5 |
| S7 | ✅ Image: nftables input filter, narrower polkit rule for NetworkManager, reboot by day for security updates | agent | SPEC §8; reboot: #215 |
| S8 | ✅ Wi-Fi credentials without control characters | agent | #204 |
| S9 | ✅ Update end to end in CI: the built image boots in a container, installs a newer signed release, rolls it back when asked and rolls back a broken one by itself; a release is published only after it passed | agent | Benjamin, 2026-10-17; `tools/e2e/update-e2e.sh`, job `update-e2e` |
| S10 | ✅ After unpairing (or deleting the account) a camera with an offline code stays locked; the new pairing code only after that login or in the setup network | agent | Security review 2026-11-04, Benjamin's OK the same day; SPEC §7.4 Unpairing |

Leftovers of the hub audit (2026-10-13), done 2026-10-14 after Benjamin's "Mach alles":

- L2: meteors of other owners' cameras are triangulated only when both owners joined the
  network (`Device.network`, switch "Kameranetz" on the camera page and in the app API);
  showing rounded coordinates on a public page no longer counts as consent.
- L5: login attempts count per address and IP (10 per 15 min), plus a cap per address
  across all IPs (100 per 15 min, 500 per day).
- L6: the local-login confirm page shows the target host large and warns when it does not
  look like a home network or VPN address; other addresses stay allowed (SPEC §7.4 A).
- HSTS with `includeSubDomains` on allskyhub.org (all its names point to this server and
  answer over HTTPS); own domains keep plain HSTS, their subdomains are not ours.
- `/healthz` keeps the commit: the admin deploy checks it, and the code is public anyway.

Third review (2026-12-26, hub, app, agent, deploy since 2026-11-04): public pages compute
from a rounded place and show no aircraft (SPEC §6.8, Benjamin); the password is chosen
after the link in the mail; keys of widgets and Home Assistant end with the password;
unpairing also clears YouTube, late fireballs and passes; limits for fetched pictures.

## Needs Benjamin / hardware

- First boot of the image on the spare Pi 4 (SD card ordered); test with `"camera": "sim"`.
- Raspberry Pi HQ camera (CS mount) to test the rpi-hq profile; fits the Altair 1.55 mm.
- Apple developer account (open), Play Console via WebInx.
- Housing: Daniel Nimmervoll's design.
- ~~Update signing keys~~ done 2026-10-13: both public keys in the image, the main key as
  secret of the reviewed environment `release` (docs/updates.md); revocation with the key list.
