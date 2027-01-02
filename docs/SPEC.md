# allskyhub – Specification (draft v0.2)

This document is the contract for the data model, the device protocol and the camera
behaviour. Code references its sections (`# SPEC §4.3`). When code and spec disagree,
the spec is changed first.

## 1. Goals

allskyhub is a plug-and-play all-sky camera: a Raspberry Pi with a known camera, a
preinstalled image, a phone app and an optional hosted hub. It is built around the
problems people actually report with existing all-sky software (see
`docs/research.md`):

1. **Zero-touch setup.** Flash or buy, power on, pair with the phone. No SSH, no
   installer, no dependency builds.
2. **Curated hardware.** A short list of tested camera/lens/Pi combinations, each with a
   profile (§3). Anything else is "community supported".
3. **Outbound only.** The camera connects out to the hub. No port forwarding, no FTP, no
   web hosting.
4. **Capture never depends on the network.** The camera keeps capturing, storing and
   processing when the hub is unreachable and catches up later.
5. **Safe updates.** Signed update packages with automatic rollback (§8).
6. **Good images out of the box.** Auto exposure, day/night switching, darks, mask and
   focus help work without tuning (§4).
7. **Mobile first.** Every routine task can be done from the phone.

Non-goals for v1: arbitrary cameras, Windows/macOS capture, self-built overlay editors.

## 2. Architecture

```
 camera (Pi)                      hub (server)                 phone
 ┌────────────────────┐  HTTPS/   ┌──────────────────┐  HTTPS  ┌──────────┐
 │ allskyhub-agent    │──WSS────▶ │ device API       │ ◀────── │ app      │
 │  capture loop      │  (out)    │ web + app API    │         │ (Flutter)│
 │  processing        │           │ public sky pages │         └──────────┘
 │  local web UI      │           │ push alerts      │
 └────────────────────┘           └──────────────────┘
```

- **Agent** (`agent/`, GPL-3.0-or-later): runs on the Pi, owns the camera.
- **Protocol** (`packages/protocol/`, Apache-2.0): message models shared by agent, hub
  and third parties.
- **Hub** (`server/`, AGPL-3.0-or-later): pairing, storage, public pages, alerts. The
  project's hosted hub runs at `allskyhub.org`; anyone can run their own.
- **App** (`app/`, Apache-2.0): Flutter, built for Android and iOS with Codemagic.

## 3. Hardware profiles

A profile describes one tested combination: Pi model, camera driver and model, sensor
size and pixel size, lens (focal length, f-number, projection), exposure and gain
limits, and the default image circle. Profiles are data files shipped with the agent.

Initial targets (to be confirmed on real hardware):

| Profile | Pi | Camera | Lens |
|---|---|---|---|
| `zwo-asi678mc` | Pi 4 / Pi 5 | ZWO ASI678MC (IMX678) | 1.55–2.5 mm fisheye |
| `rpi-hq` | Pi 4 / Pi 5 | Raspberry Pi HQ (IMX477) | 1.55 mm fisheye |

## 4. Capture

### 4.1 Loop

The agent captures continuously. For every frame it decides the mode (§4.2), asks the
exposure controller (§4.3) for exposure and gain, captures, stores (§4.5) and passes
the frame to processing. The pause between frames is configurable per mode (default:
day 30 s, night 0 s).

By day the setting `day_capture` decides (Benjamin, 2026-10-13): `save` (default) stores
day frames like night frames; `live` takes them for the live image and the hub's latest
image but does not store them (no day products, no day frames in the archive); `off`
takes none and only checks the sun every minute, so the night starts on time.

**Pausing.** The owner can pause capture in the local UI (e.g. to clean the dome) and
resume it; the pause survives restarts (`<data>/capture-paused`) until resumed. While
paused the agent takes no frames, reports `capture_paused: true` in `status` (§6.3), and
neither the heartbeat nor the watchdog (§8.1) counts it as a stall; the hub's monitoring
(roadmap C14) does not warn about missing pictures.

**Flip and rotation.** `image_flip` (`none` default, `horizontal`, `vertical`) and
`image_rotate` (0 default, 90, 180, 270, clockwise) turn every frame right after capture,
before anything else sees it, so stored frames, products, detections and the live image
all show the turned picture. Hot pixels, the sky mask and the orientation are pixel maps
of the old picture: a change of either setting discards them and they are learned again
(§4.6–§4.8).

### 4.2 Day and night

The mode follows the sun's elevation at the camera's location:

- `night` when the elevation is below `night_angle` (default −6°),
- `day` when it is above `night_angle + hysteresis` (default hysteresis 1°),
- otherwise the previous mode is kept.

The sun position uses the NOAA approximation (accuracy better than 0.1° near the
horizon, more than enough here). Time comes from an injected clock.

### 4.3 Auto exposure

The controller aims for a target mean brightness (`target_mean`, 0..1, default day
0.35, night 0.20) measured inside the mask. The owner sets them as `day_target_pct` and
`night_target_pct` (5..80 %; Allsky's `daymean`/`nightmean`).

- It works in log space: `ratio = target / measured`, damped as
  `ratio ** damping` (default 0.7) and clamped to `[1/8, 8]` per frame, so a single odd
  frame cannot swing the exposure wildly.
- Exposure is changed first. Gain is raised only when the exposure is at its mode's
  maximum, and lowered first when the image is too bright.
- A measured mean of 0 is treated as `1/65536` so the controller can always recover.
- On a mode change the controller starts from that mode's last known good values.

**Moon mode** (roadmap L20, setting `moon_mode`, default on). At night, while the moon is
above the horizon and at least half lit, the night target is 0.6 times the night
target (0.12 for the default 0.20), so the moonlit sky and the landscape do
not burn out; as always, gain only rises once the exposure is at its maximum. The moon
position and phase come from `allskyhub_sky.astro` (low precision, Meeus). Switching in or
out of moon mode only moves the target; the damping above makes the change gradual.

### 4.4 Frame metadata

Every frame carries: capture time (UTC), mode, exposure (µs), gain, measured mean,
sun elevation, sensor temperature if available, the profile id, and `bad` (§4.9; null
for a good frame, missing from older agents).
A frame with a linear file (§4.15, draft) also carries `linear: true` and `wb`
`{red, blue}`, the gains on red and blue that its values still need (green is 1); both
missing for every other frame.
Frames fused with short exposures (§4.13) also carry `hdr`
`{short_exposures_us: [..], short_gain, region_px}`; missing for every other frame.

Timestamps come from the system clock, synchronized by NTP. A Pi has no real-time clock,
so after a boot without network the clock can be wrong: the agent reports
`time_trusted` (true once the clock is NTP-synchronized) in every `status` (§6.3), and
the hub treats frames from a device with `time_trusted: false` as possibly misdated.

### 4.5 Storage

Frames are stored as JPEG under `<data>/images/<night-id>/` with a thumbnail. The
*night id* is the date of the evening the night started: frames before local noon
belong to the previous day's id, so a whole night lands in one folder. Retention is
by days, once a day after the night products: a night older than `keep_days` (§6.9,
default 14) loses its frames, their thumbnails and its frame index, but keeps the night
and day products, detections and sky data (about 50 MB instead of 1–2 GB); older than
`keep_product_days` (default 90, at least `keep_days`) the whole night is removed
(Benjamin, 2026-10-19, after Allsky issue #3650). An import of an existing installation
raises `keep_days` to that installation's image retention and to the age of its oldest
night, and `keep_product_days` to its product retention (indi-allsky keeps them apart)
and to `keep_days`. And by free disk space: every 10 minutes the oldest nights are removed until at least 10 % of the disk is free; the current night is never removed.

### 4.6 Hot pixels

No dark frames: they need the lens covered. The agent finds hot pixels itself in the
minimum of the night's frames (sun ≤ −12°, one frame per 10 min, at least 12 frames over
2 h): stars and clouds have moved on, a hot pixel is a spot of at most 4 px that is much
brighter than its surroundings. A pixel is corrected only if it was found in two nights
in a row (the first night's map alone until then). The map is rebuilt every night, kept
in `<data>/calibration/hotpixels.npz`, built from raw frames, and every frame is stored
with the mapped pixels and their 3×3 neighbourhood replaced by the local median.

### 4.7 Sky mask

The agent learns which part of the frame is sky: in the median of a night's frames (sun
≤ −12°, one per 10 min, at least 12 over 2 h) the glowing sky is brighter than trees,
roofs and the corners outside the lens; Otsu's threshold and the largest bright region,
with holes filled, give the mask. A mask covering less than 20 % or more than 97 % of
the frame is not used. It is relearned every night, kept in
`<data>/calibration/skymask.png`, and used for metering (§4.3), the detections and the
sky values in `status` (§6.3); until there is one, the profile's image circle is used.

The owner can draw areas in the local UI (roadmap L8), kept in
`<data>/calibration/skymask_edits.json` as `{exclude, include}`, each a list of polygons
of 3–200 `[x, y]` points in fractions of the frame (at most 30 polygons). `exclude` is never
sky, `include` always is; they apply on top of the learned mask (or, until there is one,
the image circle) from the next frame on and survive relearning.

Each detector has a level in the settings (§6.9): `detect_meteor`, `detect_aurora`,
`detect_lightning`, `detect_nlc`, `detect_transient` (roadmap L27), one of `off`, `low`, `normal` (default), `high`. `off`
runs no detection of that kind; the other levels move only the threshold that separates
faint events from false alarms.

### 4.8 Orientation

The agent plate-solves a clear frame (sun ≤ −18°, sky meter ≤ 10 % cloud and ≥ 150
stars, with a second clear frame 20–40 min earlier whose points mark text and hot
pixels) against the stars brighter than magnitude 3 (Hipparcos) at the frame's
mid-exposure time and the camera's location; the clock must be trusted (§4.4). Two
point pairs give guesses for centre, scale and rotation; the best are refined with the
lens r = a1·t + a3·t³ (t = zenith angle / 90°), a small tilt and a shrinking search
window, and only a clear winner (≥ 12 stars, ≤ 0.6° RMS, no close rival) is accepted.
At most 3 tries a night, solved again after 7 days; the result is kept in
`<data>/calibration/orientation.json` and reported in `status` (§6.3).

The fitted lens maps a direction (alt, az) to a pixel (x, y) of the solved frame:

1. Tilt: the camera axis leans `tilt_east_deg` toward east and `tilt_north_deg` toward
   north. With τ = √(tilt_east² + tilt_north²) and φ = atan2(tilt_east, tilt_north), the
   axis is a = (sin τ·sin φ, sin τ·cos φ, cos τ) in (east, north, up); the direction
   v = (cos alt·sin az, cos alt·cos az, sin alt) is rotated by τ about k = a × (0, 0, 1)
   / |a × (0, 0, 1)| (Rodrigues), giving alt′, az′. Without tilt alt′ = alt, az′ = az.
2. t = (90° − alt′) / 90°, r = a1·t + a3·t³.
3. ang = north_deg − az′ when `mirrored`, else north_deg + az′;
   x = cx + r·sin ang, y = cy − r·cos ang.

`cx`, `cy`, `a1`, `a3` are pixels of a `width` × `height` frame; for another size of the
same frame (thumbnails, the latest image) they scale with the width.

**Lens refit over several nights** (roadmap R9, Benjamin 2026-12-04, after RMS #1154/#1158).
Between the solves, once a night on a clear frame chosen as above, the agent matches the
stars from the kept orientation (the same refinement, on this frame alone) and keeps the
pairs (alt, az, x, y), at most 400 a night, of the last 7 nights in
`<data>/calibration/lens_pairs.json`. From 3 nights on it fits the lens (`cx`, `cy`,
`a1`, `a3`, rotation and tilt) to all pairs at once and keeps it under the same rule
(≥ 12 stars, ≤ 0.6° RMS) as the orientation, `solved_at` the frame's time and `nights`
the nights fitted over. When one night's own fit lies more than 0.25° in rotation or tilt,
or more than 0.3 % of the frame width in its centre, from the kept orientation, or after
a solve that does, the camera moved: the pairs start again, and that fit is the
orientation (`nights` 1). Another frame size starts them again too. A kept refit counts as
a solve for the 7 days.

**Local fit for bright meteors** (fireball package B, Benjamin 2026-11-05). For a meteor
with `peak` ≥ 0.9 or a track of at least 15° in the sky, the agent fits the stars of the
event's own frame within 15° of the track (magnitude ≤ 4, Hipparcos, at the mid-exposure
time), starting from the orientation, with a small correction: a shift in altitude and
azimuth and a rotation about the track's midpoint, each at most 1°. It is accepted only
with ≥ 8 stars and ≤ 0.25° RMS; then the meteor's `track`, its ends and `track_rms_deg`
(§6.4) use it, otherwise the orientation, with `track_rms_deg` = `rms_deg`. The fit takes
at most 2 s of CPU on a Pi 4 and capture never waits for it.

### 4.9 Bad frames

Roadmap L19. A frame whose measured mean (§4.3) is below `bad_dark_pct` (default 2 %) or
above `bad_bright_pct` (default 90 %) is a bad frame, typically while the exposure is
still catching up at dusk or dawn, or when a light is switched on next to the camera. It
is stored as usual and marked in its metadata: `bad` is `dark` or `bright`. It is never
deleted for this: detections run on it as on every other frame (a lightning flash makes
a frame bright), and retention (§4.5) removes it with its night. Bad frames are left out
of the night products (§5.2), the loop on the live page and the image grids of the local
UI and the hub; the local archive shows them on request. `bad_frames` (default on)
switches the marking off. A light that lights up one frame without making it bright is
not a bad frame; the startrails leave such flash frames out by themselves (§5.2, roadmap
L32). Blur and dew are not judged per frame here: dew and dirt are
recognised over many frames on the hub (roadmap C12).

### 4.10 Flat field

Lenses darken toward the edge of the image circle (vignetting), and dust on the dome
leaves soft spots. The agent corrects both with a flat: a smooth gain map, kept in
`<data>/calibration/flat.npz`, by which every frame is divided right after the hot
pixels (§4.6), so stored frames, products, detections and the live image all use it.
The division happens on linear values: ZWO frames are linear, libcamera frames are
linearised with the sRGB curve first and encoded again afterwards. The gain is clamped
to at most 2.0, so the noisy edge is never amplified more than that.

**Twilight flat (measured).** In evening or morning twilight (sun 0° to −8°) the agent
collects 25 frames whose measured mean lies between 15 % and 35 %, the auto exposure
(§4.3) aiming at 25 % with gain held at its lowest, each normalised to its mean. Their median is
fitted as radial(r) · plane(x, y): a smooth curve of the distance from the lens centre
(the orientation's `cx, cy`, §4.8, else the profile's image circle) times a tilted plane.
The plane is the twilight sky's gradient toward the sun and is thrown away; the radial
part is the flat. It is checked in 24 zones (3 rings × 8 directions, the outer ring at
85 % of the image-circle radius): a zone is valid when it has no clipped pixels and
its value differs by at most 3 % between the first and last 12 frames. The flat is
accepted with at least 20 valid zones and a fit residual of at most 3 %. A flat is taken
again every 30 days, or after a change of `image_flip`, `image_rotate` or the
orientation's centre by more than 2 % of the radius.

**Night flat (estimated).** Until there is a twilight flat, the agent estimates the
radial part from the median frame it already builds for the sky mask (§4.7), using only
pixels inside the mask, without stars (a 15 px median filter) and above 20° altitude.
The night sky brightens toward the horizon by itself (airglow, light pollution), so this
flat is not used for measuring: it is used for the stored and live image and for the
detections, but `sky.sqm_mag` and the cloud maps (§6.3) are measured without it.
It is used only after two nights whose curves differ by at most 5 %, and never when the
twilight flat exists. `sky.sqm_mag` is always measured without any flat, as its zero
point was calibrated (Benjamin, 2026-11-15); the twilight flat counts for the cloud maps.

A flat whose largest gain exceeds 2.0 or whose curve is not monotonic within 5 % is not
used (no correction then), and the reason goes into `status`. libcamera already corrects
lens shading in its ISP; on such cameras the measured flat is usually near 1 and is then
not applied (largest gain below 1.03).

`flat_correction` (§6.9): `auto` (default) as above, `off` none. `status` (§6.3) gains
an optional `flat`: `{source: "twilight" | "night" | null, at, max_gain, reason}`.

### 4.11 Night white balance

At night the camera's own white balance drifts (ZWO has none worth using, libcamera's
AWB follows the noise). With `night_wb` set to `auto` (default when `wb_r` and `wb_b` are
not set by the owner), the agent sets the camera's white balance itself: every 10
minutes it takes the median R/G and B/G of the sky pixels in the mask (§4.7) above 20°
altitude, without stars, of the newest good frame (§4.9), and moves the gains toward
grey with an exponential mean over 1 hour. The gains stay within ±40 % of the profile's
default and change by at most 5 % per step. It holds the last values (does not learn)
while the moon is up and at least half lit, while cloud cover is above 0.5 (clouds
reflect street lights), and while an aurora is detected (§5.3), so a green sky stays
green. By day and with `night_wb: fixed` the owner's or profile's values are used.
Without an orientation, "above 20°" is the sky mask within 0.78 of the image circle's
radius around the frame centre. The gains are kept in `<data>/calibration/whitebalance.json`
as factors on the normal values. Only cameras whose white balance the agent sets (ZWO)
do this; libcamera cameras keep their own AWB until their profile has fixed gains.

### 4.12 Live stacking

For a calmer live image the agent can average the newest frames (a rolling mean
without star alignment): at most 8 frames that span at most 15 s from the start of the
oldest to the end of the newest, so stars do not trail visibly. Long exposures and frames
taken far apart (the day delay) therefore stay single; a change of mode, a new frame size
and focus mode start anew. The frames are kept at the live image's width. The stack
only feeds the local live image (§7); the hub's latest image is the stored frame, and
stored frames, detections, products and the sky values stay single frames.
`live_stack` (§6.9): `auto` (default) or `off`. Timelapses are built from the stored
single frames as before.

### 4.13 Moon HDR (experimental, Benjamin 2026-11-25)

Near full moon the long night exposure burns out the moon and a wide halo around it,
while the stars need that exposure. With `moon_hdr` (§6.9, `off` default, `on`) the agent
takes a few short exposures right after each night frame and fuses them into the stored
picture around the moon. Measured on 2026-11-24 with a ZWO ASI678MC (8-bit frames, full
moon at 9° to 68°, agent 0.1.13 test sets):

- **When.** Night mode, the moon above the horizon and at least half lit (as moon mode,
  §4.3), and the previous long frame has a saturated patch (any channel at least 245 of
  255) of at least 0.05 % of the sky mask that contains the moon's predicted position
  (orientation §4.8; without one, the largest saturated patch). Otherwise no short
  exposure is taken.
- **Short exposures.** Gain at the profile's lowest, a fixed ladder of 1, 10, 100 and
  500 ms. 1 ms holds the moon's disc (brightest value about 190–230 of 255); 500 ms holds
  the halo the long frame saturates; the steps between keep every part of it in one
  frame's usable range (8-bit spans about a factor of 30). They are not computed by the
  auto exposure (§4.3): fixed values, the long frame is untouched. Cost: about 0.6 s of
  exposure plus four readouts per frame.
- **Fusion.** Exposure fusion (Mertens: per-pixel weights from contrast and good exposure,
  saturation weight 0, exposure weight 3, blended in a Laplacian pyramid) of the long
  frame and the four short ones, on the frames as stored (after hot pixels and flat), no
  radiance and no tone curve. Only the moon's region takes part: the saturated patch,
  grown by 40 px and feathered (Gaussian, σ 25 px); outside it the stored frame is the
  long frame exactly. Inside, the fused values are matched to the long frame at the
  region's edge by a power curve (`255 · (v/255)^γ`, γ from the medians of the band where
  the long frame is not saturated), so no ring shows.
- **What uses which.** The stored frame, thumbnail, live image, the hub's latest image and
  the timelapse show the fused picture. The auto exposure, bad frames (§4.9), sky values
  (§6.3), star sizes, clouds, sky brightness and every detection run on the long frame,
  so measurements do not change with the setting. The short frames are not stored;
  `hdr` in the frame metadata (§4.4) says what was fused.
- **What it gives.** Through an all-sky lens the full moon is only 10–15 px wide: the
  result is a bright core with its spikes and a darker, smooth halo instead of a white
  blot, not a moon with craters. Glare inside the lens and the dome (ghosts, reflections,
  the veil around the moon) is not saturation and stays. Tried and dropped: merging on
  linear values with a highlight roll-off (the halo became a flat grey disc, the disc a
  point) and logarithmic tone curves (visible steps in the halo).

### 4.14 Night denoising (roadmap R8, Benjamin 2026-12-04)

With `night_denoise` (§6.9: `off` default, `low`, `high`) the agent smooths the stored
night picture (after hot pixels, flat and moon HDR, before it is saved), after indi-allsky
#2759/#2774. The frame is turned into brightness and two chroma channels: the chroma
channels get a median (3 × 3 `low`, 5 × 5 `high`) against colour noise, the brightness a
bilateral filter (diameter 5, σ colour 12, σ space 3 for `low`; 7, 22, 5 for `high`), which
keeps edges and stars. Day frames, focus mode and the frame the agent measures stay as
captured: the auto exposure, bad frames (§4.9), sky values (§6.3), every detection and the
plate solve (§4.8, solved on the captured frame, not on the stored picture) do not change
with the setting. The stored frame, thumbnail, live image, the hub's latest image and the
night products show the denoised picture.

### 4.15 Linear frames for the deep stack (draft, Benjamin 2026-12-18)

The deep stack (§5.2) from the stored JPEGs is not good enough to show (the first real
ones, 2026-12-15): 8 bits, the JPEG compression and a gain near its maximum leave the
faint Milky Way inside the rounding, and no development brings back what is not there
(tried with bortle). In the hours that count for it the agent therefore keeps the
sensor's own values next to the stored frame.

**When.** A camera whose profile (§3) names a raw mode, at first `zwo-asi678mc` (RAW16),
takes every night frame raw (once its Bayer pattern is known, below); every other camera
keeps the deep stack from its JPEGs. The image type changes only with the mode (§4.2), not within a night (but for measuring the
Bayer pattern, below): a change resets the
camera's region and start position, which are set again, and the first frame after it
may be unusable on some models, so it is checked like any frame (§4.9). A *linear frame*
(below) is written for a raw frame while the sun is at or below −18°, the moon is below
the horizon, the clock is trusted and `product_deepstack` is on. Clouds do not matter
here: they are known only after the frame (§6.3 `sky`) and decide later which frames are
stacked.

**The Bayer pattern is measured** (Benjamin, 2026-12-27). The pattern the camera's SDK
names is not trusted: on the reference camera it says RGGB, the values arrive as BGGR, and
nothing the SDK reports shows it. After every open of the camera the pattern counts as
unknown. The first frame asked for raw is then taken as a colour frame, stored like any
other, and the next one raw and compared with it: over cells of 48 px of the half-size
frame, wholly inside the image circle (at least 12), the correlation of red over blue
between the two frames, for each of the four patterns. The best pattern is taken when its
correlation is at least 0.5 and at least 0.3 above the second best; it holds until the
camera is closed. Otherwise that raw frame is thrown away, a colour frame follows at once
as an exposure of its own (`captured_at` is its own start, §4.4), the night goes on in
colour frames (without linear frames), and the comparison is
tried again after 30 min. The two frames must be comparable: exposures within a factor of
2, gains within 6 dB, the colour frame read out at most 60 s before; else a new colour
frame is taken (so a camera with a longer pause between night frames stays with them). Until the pattern is decided nothing raw is
developed, stored or uploaded. Each comparison logs one line: the four correlations, the
pattern taken, and what the SDK reports (pattern and flip).

**The stored frame stays the same.** From the raw frame the agent itself makes the 8-bit
RGB frame that the camera's own conversion gave before: demosaiced, with the white balance
in force (§4.11, the camera's red and blue gains) exactly once (a ZWO camera's raw values
already carry it, so the agent puts none on; measured 2026-12-30), the camera's gamma
(linear at its default) and its step from the sensor's 12 bits to 8. So every night frame goes the same
way, and dusk or moonrise leave no break in the timelapse. Everything after it (hot pixels, flat, denoising, auto exposure,
detections, the JPEG, the hub's latest image, the other products) works on that frame as
on any other. Cadence, exposure and gain do not change. Before a release with this
section the two conversions are compared on the reference camera by a script in `tools/`
that takes the same exposure and gain first the old way, then raw: the frame means must
agree within 2 % per channel, and the plate solve and the star count must not get worse.
Star shapes are not compared; how the camera's own conversion demosaics is not known.
The colour is also compared at several white balance values, one frame each way: red and blue
over green must agree within 5 % (wider than the 2 %, as these are single frames, darker at
the low values, under a sky that changes between the two). A comparison at one value alone
hid that the white balance was put on twice (0.1.21). Release 0.1.22, which corrects that,
does not wait for this run, it follows on the first suitable night: raw red already rose by
13.1 % on 2026-12-27 when the control went from 87 to 99 (13.8 %).

**The linear frame.** Besides, the raw frame is written as
`<data>/linear/<night-id>/<name>.png`, `<name>` being the stored frame's name without
`.jpg`: a 16-bit RGB PNG at half the sensor's width and height, each pixel one Bayer cell
(red, the mean of the two greens, blue), the values as the camera gave them: no black
level taken off, no white balance put on by the agent, no hot pixel map, no flat, no curve; compressed
lightly (level 1: the noise does not compress, and more costs seconds a frame on a Pi).
About 8 to 12 MB a frame, at one frame a minute up to about 5 GB in a long winter night.
The frame's index entry (§5.1) and its `frame` message (§6.3) carry `linear: true` and
`wb` `{red, blue}`: the gains on red and blue that the values still need for the white
balance in force (§4.11). A ZWO camera's values already carry it, so it sends 1 and 1.
Whoever stacks multiplies with them; a linear frame without `wb` (none should exist) is
stacked with the gains of the nearest frame that has them, or left out when none has. The
black level is not sent: the camera's offset setting has no reliable relation to the
sensor's values, so whoever stacks measures it per frame and channel: the 1st percentile
of the pixels outside the sky mask and the image circle (not their minimum or mean:
amplifier glow sits at edges and corners), or, where fewer than 1 % of the pixels lie
outside (the circle fills the sensor), the 0.1st percentile of the sky's pixels, which
the log line (§5.2) then says.

**Space.** A card wears from writing: 5 GB a night, written and deleted, would be about
1.5 TB a year. While the hub fetches (below), the linear frame is therefore held in
memory and uploaded from there, and written to the card only if the hub has not fetched
it within two minutes; at most three wait in memory. Linear frames are the first to go: none is written while less than 15 % of
the disk is free, and the free-space rule of §4.5 removes the oldest linear frames, also
the current night's, before it removes any night. A night's linear frames are deleted
when its deep stack has been built from them on the camera, when the hub has fetched
them (§6.5), and in any case two days after the night.

**Who stacks.** The hub decides by fetching (§6.5 `upload_frame` with `variant`
`linear`): a camera whose hub fetches its linear frames uploads each one and deletes it
after the hub's answer, and builds no deep stack of its own for that night; the hub
builds it (§5.2). After a break the hub fetches the rest when the camera is back, and
builds the stack once it holds every linear frame the night's `frame` messages named, or
two days after the night from those it got (with fewer than 20, none). A camera whose hub fetched none of the night's linear frames by the
time the night products are built (no hub, an older hub, the switch off, no connection
all night) stacks them itself. The capture never waits for either (architecture rule 1):
without a connection the files stay until the space rule above takes them.

## 5. Products (M4)

### 5.1 Frame index

Every stored frame is appended to `<data>/images/<night-id>/frames.jsonl`, one JSON
object per line: the frame's metadata (§4.4, the `frame` message body). Products and
the hub's gallery read it instead of decoding every image. A missing or damaged line is
skipped. Next to it, `sky.jsonl` keeps the `sky` measurement (§6.3) of every frame that
has a cloud cover or sky brightness, for the local charts (§7).

**Estimated clear hours.** A night without sky measurements can have an `estimate.json`
next to its products: `{"clear_hours": 5.5, "method": "stars-1"}`. `clear_hours` is null
when the night cannot be judged (snow on the dome, poor video, unreadable times). A night
with a cloud cover in its `sky.jsonl` never gets one.

### 5.2 Night products

At dawn, when the mode switches from night to day, the agent builds the night's products from
that night's frames (frames with mode `night` in the night id's index) in a background
worker; capture never waits for it.
Each can be switched off (`product_keogram`, `product_startrails`, `product_timelapse`,
`product_deepstack`, `product_panorama`, `product_starogram`, §6.9); the timelapse takes `timelapse_fps` (default 25) and `timelapse_quality`
(`small`, `normal`, `high`).

- **Keogram** `keogram.jpg`: one column per frame, cut along the vertical line through
  the image centre (a 3-pixel-wide band, averaged), in capture order; height scaled to
  at most 1080 px.
- **Startrails** `startrails.jpg`: the per-pixel maximum of all frames whose mean
  brightness is at most `startrails_max_mean` (default 0.35), so twilight and moonlit
  or cloud-lit frames do not wash out the trails. Built only with at least 10 such frames.
  Only frames with the sun at or below −18° (astronomical night) count (Allsky #4525,
  Benjamin, 2026-10-22): auto exposure keeps twilight frames dark enough to pass the
  brightness test, yet their sky is lit. In a night where the sun never gets that low
  (summer north of about 48°), the limit is the night's lowest sun plus 3°, so the
  darkest part of the night is used.
  A **flash frame** is left out too (roadmap L32, Benjamin, 2026-10-15): a frame lit up
  for one exposure by a light near the camera (a lamp with a motion sensor, a car). It is
  a night frame whose mean, divided by exposure time and linear gain (10^(gain/200), gain
  in 0.1 dB), is at least 15 % above both its neighbours' and whose stored mean is at
  least 6/255 above both; a ramp at dusk or an exposure step is never brighter than both
  neighbours, and the first and last frame are kept. The frame itself stays as it is and
  is not marked bad (§4.9): it is only known one frame later.
- **Timelapse** `timelapse.mp4`: H.264, 25 fps, width at most 1920 px, `yuv420p`, built
  with `ffmpeg` from the night frames in capture order.
- **Deep stack** `deepstack.jpg` (roadmap R6, Benjamin 2026-12-04, after BluffSky;
  `product_deepstack`, default on): a Milky Way image with the stars held still. It needs
  an orientation (§4.8) and a trusted clock. The frames are the night's good ones (not bad,
  §4.9) with the sun at or below −18°, the moon below the horizon and a `cloud_cover` of at
  most 0.1 (`sky.jsonl`, §5.1); with fewer than 20 it is skipped. Every frame is turned
  back to the sky of the middle one: a direction of that moment is followed through the
  sky's turning (sidereal rate) to where the lens (§4.8) put it in that frame, and the frame
  is resampled there. Only sky counts, in the middle frame and in every other: at least
  15° above the horizon and inside the sky mask (§4.7); the rest stays black, and so does
  a place fewer than half of the frames cover. When the frames span three hours or more (the sky turns 45°; with less the Milky Way's
  band would be taken off too), what
  stands still in the camera (per pixel the median of up to 60 frames of the night: sky
  glow, light domes, vignetting) is taken off each frame first, in that frame's own
  brightness, so the frames agree where their edges cross (Benjamin, 2026-12-13: the
  first real stack had hard edges and a blotchy background). The frames are averaged at most
  2048 px wide, twice: the second time without the values more than 2.5 standard
  deviations (at least 2 of 255) from the first mean, so aircraft, satellites and meteors
  drop out. Each channel is then stretched from just below the sky's background (its
  median less half its spread, at least the 1st percentile) to its 99.9th percentile,
  with a gamma of 0.55 for the faint stars. The products message lists it as `deepstack`; a hub that does not know it skips it
  (§6.1).

  **From linear frames** (§4.15, draft, Benjamin 2026-12-18). In a night with at least 20
  linear frames that pass the same tests (good, sun, moon, `cloud_cover`), the stack is
  built from those and not from the JPEGs, on the camera or on the hub (which does more,
  below). What changes against the paragraph above:
  the values are linear from the start (the measured black level taken off, §4.15, then
  the white balance of that frame), at the linear frame's own size and at most 2048 px wide; what stands still
  in the camera (sky glow, vignetting, dark current and amplifier glow) is the per-pixel
  median of up to 60 frames spread evenly over the whole span (the sensor cools through the
  night) with the stars opened away (a
  9 px ellipse at a quarter of the size, then a Gaussian of σ 3 px there), so a star near
  the pole, which hardly moves, is not taken off with it; each frame is divided by that
  median normalised to its centre (vignetting multiplies, clamped at 0.3) after it was
  subtracted; and each frame loses its own large-scale rest before it is turned (the
  median of the sky in cells of 32 px, smoothed with a Gaussian of σ 6 cells), so no
  steps stay where frames end. The result is kept twice: `deepstack-linear.tif` (32-bit
  float RGB, not stretched, with the sky mask as alpha; kind `deepstack_linear`, never
  shown as a picture, for a development outside the camera) and `deepstack.jpg`,
  stretched from the sky's median (shown at 0.13 of white) to the 99.9th percentile with
  an arcsinh curve (softness 0.05) in place of the gamma. The worker logs one line for
  every deep stack, from linear frames or from JPEGs: how many frames, from when to
  when, which of the two, whether the background was taken off, and the black and white
  values. On the hub the product is listed for the night like one
  the camera sent; the hub keeps the night's linear frames until the stack is built and
  for 3 days after it, then deletes them.

  **On the hub** (draft, 2026-12-30). A stack in which every frame counts alike everywhere
  shows the clouds that drifted along the edge of the sky, trees and drops on the dome as
  veils, streaks and rings. The hub has the memory and the time for more; a camera that
  stacks itself stays with the paragraph above. Sizes are in pixels at 1920 px width.
  - *Frames.* A night with at least 20 frames that pass the tests above is stacked, but
    from all its good linear frames without sun and moon, whatever their `cloud_cover`,
    chosen by the stars they show: at least 65 % of the 90th percentile of the frames
    within 1.5 hours and 40 % of the night's 95th percentile; at most 300, evenly spread;
    with fewer than 20 there is no stack.
  - *What stands still.* Fine structure in the median of 40 frames (branches, masts,
    roofs) is masked. Drops and reflections are the median over the frames of what the
    stack and the background leave, and are taken off, except within 3.5° of the pole.
  - *Clouds.* In cells of 16 px a frame counts less the brighter it is than that place of
    the camera is when clear (the 15th percentile over the frames, from 12 % on), the
    patchier and the noisier. A place whose weight is below 30 % of the usual stays black.
  - *The Milky Way's glow* is told from the sky's before anything is taken off: over up to
    60 frames the cells' levels are fitted as the sum of what stands still in the camera
    (light domes, vignetting), a surface of the second degree per frame (haze) and what
    moves with the stars; the last counts within 17° of the Milky Way's plane only.
  - *Background.* Five passes: each frame's background is the median in those cells after
    the stack of the pass before (in the first, the Milky Way's glow) was taken off,
    smoothed over 10, 6, 4, 3 and 3 cells, so the glow stays in the stack. Values more than
    2.7 standard deviations from the pass before are left out. There is no division by the
    median.
  - *Fine pass.* `deepstack-linear.tif` is this stack as it is. For the picture the frames
    are averaged once more on a grid twice as fine; the sky turns between them, so together
    they show more than one alone. In each frame red, green and blue are first put onto the
    stack's stars by themselves (a surface of the third degree through up to 800 stars):
    the lens is known to half a pixel only and bends the colours differently. This picture
    may be wider than the 2048 px above.
  - *Picture.* The sky's last gradient is taken off (a surface of the second degree fitted
    off the Milky Way; off it also what is left there), and red and blue are set so that
    the stars are white on average. Stars and glow are then shown apart. The glow is what
    lies between the stars, split into sizes from 2 to 40 px; each size is raised and left
    out where it is not above its noise, and the sum gets a curve of its own over a dark,
    slightly blue sky, which is a choice and not measured. The stars are sharpened (three
    steps of Richardson-Lucy, σ 0.65 px), with an arcsinh curve and their own colours raised
    by a factor of 1.7. Nothing is painted in: no star map, no picture of the Milky Way.
    The picture is square and shows the largest circle that lies wholly
    inside the stack's sky (34 px in from its edge), so trees and cloudy edges leave no
    ragged outline.
  - *What it shows.* The hub looks for the catalogue stars (to magnitude 4) in the stack
    and corrects the lens with them (the time by up to 15 minutes, then a surface of the
    second degree). With fewer than 20 stars, or more than 0.7 px (at 1920 px) between them
    and the catalogue, nothing is named. An object of the catalogue (Messier's to magnitude
    6.6 and 16 more clusters and nebulae) counts as seen when the median light in its
    circle, less that of the ring around it, is higher than at 96 % of up to 400 other
    places nearby and stands out by 3 times their scatter; as clear from 99 % and 4.5 times
    on. Measured at 700 empty places of one night, 3 % counted as faint or more and 1 % as
    clear, so now and then an object is named that does not show. The six dim nebulae
    beyond Messier's list (Rosette, California, North America, Heart, Soul and IC 1396) are
    named only when they would count as clear, and then as faint, because the stars in them
    may be what is seen. A planet counts when a point lies within 0.6 px of its place and
    the chance of a star there is below 1 %; Uranus and Neptune are never more than faint.
    The picture's page on the hub and in the app has a switch that draws constellations,
    star names and these objects over it, and lists them; the picture itself stays as it
    is. Only who sees the picture sees them.
- **Panorama** `panorama.mp4` (roadmap R7, Benjamin 2026-12-04; `product_panorama`, default
  off): the horizon unwrapped as a 360° strip from 0° up to 40° altitude through the lens
  (§4.8), north at the left edge, east to its right, one video frame per night frame. Below
  the strip a camera window 90° wide shows the same band larger and pans once around the
  horizon over the video, starting at north; a frame on the strip marks where it looks.
  Below the horizon and outside the image stays black. It needs an orientation and a
  trusted clock, like the deep stack, and at least 10 frames.
- **Starogram** `starogram.mp4` (roadmap R7; `product_starogram`, default off): the star
  trails growing frame by frame, each video frame the per-pixel maximum of the startrails
  frames so far (the same frames as `startrails.jpg`: dark enough, astronomical night, no
  flash frames; at least 10). Below them runs the keogram of those frames, filled up to the
  current frame, with a line where it stands.

  Both are H.264 with `timelapse_fps` and `timelapse_quality`, at most 1920 px wide and
  1080 px high (1280 by 720 on a Pi with less than 1 GB of memory), the frames piped to
  `ffmpeg` without temp files. Their thumbnail is the panorama's middle frame and the
  starogram's last one. The products message lists them as `panorama` and `starogram`
  with `duration_s`; a hub that does not know them skips them (§6.1). Like the timelapse
  the hub fetches them only when someone opens them.

Each product gets a thumbnail in `thumbnails/` (same name, `.jpg`). A product that
cannot be built (too few frames, no `ffmpeg`) is skipped and logged; the others are
still built. Building again replaces the old files (written to a temp name, then
renamed). Products of a night are kept as long as its folder (§4.5).

**Day products** (roadmap L21). At dusk, when the mode switches from day to night, the
agent builds `day-timelapse.mp4` (`product_day_timelapse`, default on) and
`day-keogram.jpg` (`product_day_keogram`, default off) the same way from the day frames of
that local date: the morning's frames are in the previous night id's folder (before
noon, §4.5), the afternoon's in the current one; the files go into the current one. They
are listed in that night id's `products` message (§6.3) as `day_timelapse` and
`day_keogram`, sent again when they have been built; a hub that does not know these
kinds skips them (§6.1).

**Mini timelapse** (`product_mini_timelapse`, default off): every 10 minutes the agent
renders the last hour's good frames (at most 640 px wide, 25 fps) to `<data>/live/mini.mp4`
for the live page; it is replaced each time and never archived.

### 5.3 Detections

Meteor, lightning, aurora, noctilucent clouds, sky quality and cloud cover are emitted
as protocol events (§6.4).

### 5.4 Keolapse

The local archive (roadmap L21) shows the keograms of a range of nights side by side, each
night's `keogram.jpg` scaled to the same height (540 px) and a width of 48 px, oldest on
the left, at most 92 nights. It is built on request (`GET /api/keolapse.jpg?from=&to=`,
night ids) from existing keograms and cached in `<data>/cache/` until a night in the
range changes; nights without a keogram leave a grey gap.

## 6. Device protocol v1 (draft)

### 6.1 Transport

The agent opens an outbound WebSocket (`wss://<hub>/device/v1/ws`, default hub
`allskyhub.org`) and uses HTTPS for registration, tokens and uploads (§6.6). Every
WebSocket message is an envelope `{v: 1, type, id, ts, body}`.

**Compatible changes.** Within v1 either side may add optional fields to any message,
request or answer. Receivers ignore fields they do not know, so a hub can be newer than
its cameras and the other way round. Likewise a receiver skips a list entry whose kind
it does not know (e.g. a new product kind in `products`, §6.3) instead of rejecting the
whole message. Only where a person's input is checked (the public
profile, §6.8) is an unknown key an error. A new message type or command is announced in
`capabilities` (§6.3) or simply not used against an older peer. Cameras in the field may
run an older agent for a long time, so a hub must never require a new field from them.

The WebSocket upgrade and every upload carry `Authorization: Bearer <access_token>`
(§6.2, step 5). The hub closes the WebSocket with:

| Code | Meaning | Agent does |
|---|---|---|
| 4401 | token expired or invalid | gets a new token, reconnects |
| 4403 | device is no longer paired | registers again (§6.2) |
| 4409 | a newer connection of the same device took over | does not reconnect on this socket |

The agent reconnects with exponential backoff (1 s doubling to 5 min, with jitter). The
backoff starts anew only after a connection stayed up for 60 s; a 4401 within that time
waits like any other failure, only an expired token is renewed at once. A 429 or 503 waits
at least its `Retry-After` (seconds, at most 1 h).

### 6.2 Identity and pairing

**Identity.** Each device generates an Ed25519 key pair on first boot. The private key
lives at `/var/lib/allskyhub-agent/device.key` (mode 0600) and never leaves the device;
losing it means pairing again as a new device. The **device id** is the lowercase
RFC 4648 base32 encoding, without padding, of the first 16 bytes of
SHA-256(raw 32-byte public key): 26 characters, `[a-z2-7]`.

**Proof of possession.** The device never relies on its clock to authenticate (no RTC).
It asks the hub for a nonce (`POST /device/v1/challenge`, valid 5 minutes, single use) and
signs the UTF-8 bytes

```
allskyhub-v1\n<purpose>\n<device_id>\n<nonce>
```

with its private key, `purpose` being `register` or `token`. Keys and signatures travel
base64url-encoded without padding.

**Pairing.**

1. The camera gets onto the network: through the app in setup mode (§7.1), with a setup
   file on the SD card (§7.3), or by Ethernet. The app then finds it on the home network
   (§7.2).
2. The agent registers (`POST /device/v1/register` with public key, profile, agent
   version, nonce and signature). While the device is not paired the hub answers with a
   **pairing code**: 6 characters from `ABCDEFGHJKMNPQRSTUVWXYZ23456789` (no 0/O, 1/I/L),
   shown as `ABC-DEF`, valid 15 minutes. Registering again returns the same open code
   until it expires, then a new one. The agent repeats the registration about every 5 s
   until the answer says `paired: true`.
3. The device has no display. The agent exposes the current code on its local setup API
   and web UI (§7). In the normal flow the app reads the code from there and claims it
   through the hub's app API with the user's account, so the user never types it. Typing
   the code into the hub's web UI is the fallback. Claiming binds the device to the
   account. Codes are single use; the hub rate-limits claims per user and per IP and
   answers unknown, expired and used codes the same way.
4. Once paired, registering returns `paired: true` and no code. If a user removes the
   device from their account, the hub closes its WebSocket with 4403 and the next
   registration returns a new code.
5. **Token.** The paired agent gets an access token (`POST /device/v1/token` with device
   id, nonce and signature; valid 1 hour) and uses it as bearer token for the WebSocket
   and uploads. It fetches a new one before expiry or after close code 4401.
6. **Hub keys.** The token answer also carries `hub_keys`, the hub's current Ed25519
   public keys for signing local logins (§7.4): `[{kid, public_key}]`, `public_key`
   base64url without padding. The agent replaces its stored list with every token
   answer. The hub signs with its newest key and keeps an old key in the list for at least
   30 days after rotating. Trust in these keys rests on the TLS connection to the hub, as
   everything else in this protocol does.

### 6.3 Device → hub

- `hello`: device id, profile, agent version, capabilities, and `settings_schema`
  (§6.9): the settings this device has, so that the hub's web UI, the app and the local UI
  build the same settings form from it.
- `status`: mode, last exposure/gain/mean, temperatures, disk, uptime, `time_trusted`
  (§4.4), and `settings`, the current value of every key in `settings_schema` (§6.9;
  at least `{latitude, longitude, timezone, camera, day_delay_s, night_delay_s}`,
  location null until known), and
  `sky` (null until the first frame is measured): `{at, night_id, cloud_cover, sqm_mag,
  stars, hfr}` measured on the newest frame. `at` is that frame's `captured_at` and
  `night_id` its night (§4.5); status repeats the last `sky` until a new frame is
  measured, so the hub keeps one sample per `at`. `cloud_cover` (0..1) comes from the
  stars visible in the upper sky at night (sun ≤ −12°), by day (sun ≥ 3°) from the sky's
  colour (roadmap L22, approximate like `sqm_mag`), else null. By day it is the share of
  sky pixels whose HSV saturation (max − min)/max is below the camera's threshold T: pixels
  inside the sky mask, at least 15° above the horizon and more than 25° from the sun (so
  only with an orientation, §4.8), on the frame scaled to 960 px width; null when more than
  20 % of them are clipped (glare). T is the midpoint between this camera's overcast and
  clear sky: (5th + 95th percentile of the frame medians of that saturation over the day
  frames of the last 30 days) / 2 once there are at least 10 days, else 0.35. Each value
  is the median of the day values of the last 15 minutes. A fixed blue-to-red threshold
  fails on cameras without an IR cut filter such as the ASI678MC, where an overcast sky
  stays bluish; the camera's own clear and overcast levels still differ clearly (on the
  test camera 0.47 and 0.25; checked on 2546 day frames against a forecast model and
  against frames judged by eye, about 80 % right in three classes, Benjamin, 2026-10-17).
  Known errors: glare and ghost rings read as cloud, thin cirrus as clear, snow, dew or
  drops on the dome as cloud, fog as cloud. `sqm_mag` (mag/arcsec², approximate until calibrated) is the
  sky background normalised by exposure and gain, only at astronomical night (sun ≤
  −18°), else null. `stars` is the number of stars detected at night, else null. `hfr` (optional) is the
  star size at night (sun ≤ −12°), else null: the median half-flux radius in pixels of
  up to 25 unsaturated stars in the central 40 % of the short side (the zenith), measured
  on the full frame; null with fewer than 10 such stars or fewer than 150 `stars` in the
  frame (under clouds the few left are mostly hot pixels and noise, which look sharper
  than real stars), and null unless `cloud_cover` is below 0.3 (thin clouds make the
  stars look sharper too). Lower is sharper; it grows when the
  focus shifts or the dome fogs up before the stars disappear.
  `cloud_map` (optional, roadmap H4; null or missing unless all of: sun ≤ −12°, a trusted
  clock and an orientation, §4.8): cloud cover per sky cell, a list of 24 values, each
  0..1 or null (not judgeable). Cells are 8 azimuth sectors × 3 altitude bands, listed band
  by band from the horizon up and within a band by sector: index = 8·band + sector. Sector
  k (0..7) covers azimuth (k·45° − 22.5°) .. (k·45° + 22.5°), azimuth from north over east,
  so sector 0 is centred on north, 2 on east, 4 on south, 6 on west. Bands: 0 = altitude
  15°..40°, 1 = 40°..65°, 2 = 65°..90°; a direction on a limit belongs to the higher sector
  or band, altitude below 15° to none. A cell's value is 1 − found/expected over the
  catalogue stars down to magnitude 4.0 whose position at the frame's mid-exposure lies in
  the cell and inside the sky mask (§4.7): expected counts them, found those with a
  detected star within 1° of the position (§4.8 lens). A cell is null with fewer than 3
  expected stars (mostly obstructed or too small) and when its centre is within 25° of a
  moon that is at least 25 % lit. The map is not smoothed over time; the hub averages
  if it wants to.
  `transparency_map` (optional, roadmap L26; null or missing whenever `cloud_map` is, and
  until the camera has a photometric reference): how much the sky dims the stars, per sky
  cell of the same 24-cell layout as `cloud_map`, each value the extinction in magnitudes
  (0.00..2.50, 0 = as clear as the camera's clearest nights) or null. The camera measures
  the catalogue stars down to magnitude 5.0 in the cell and inside the sky mask by aperture
  photometry on the measured frame (an aperture of radius 3.5 px of a 3840 px wide frame,
  scaled with the width, centred on the brightest pixel within 4 px of the predicted
  position, the background the median of a ring from 7 to 11 px). Its instrumental
  magnitude −2.5·log10(flux) is normalised by exposure and gain like `sqm_mag`. A star
  without a positive flux counts as 2.50 mag dimmed. A cell's value is the median over its
  stars of (instrumental − slope·catalogue − zp[band]), clipped to 0..2.50, with at least 5
  stars, else null; cells near a lit moon are null as in `cloud_map`.
  The reference `{slope, zp: [band 0, 1, 2], frames, updated_at, width, height}` is in
  `<data>/calibration/photometry.json`. It is fitted on frames with the sun ≤ −18°,
  `cloud_cover` ≤ 0.05 and no moon at least 25 % lit above the horizon: `slope` and `zp`
  per band by least squares over each frame's stars, the reference being the per-band
  90th percentile (the clearest) of the frames of the last 30 nights, after at least 20
  such frames from at least 2 nights. The band term takes up the extinction by airmass, so
  0 near the horizon means "as clear as usual there". A new orientation of another frame
  size, another camera or another profile starts the reference again.
  `transparency` (optional, roadmap L26): the median of the non-null cells of bands 1 and 2
  (above 40°), else null. Both are rounded to 0.01.
  `brightness_map` (optional, roadmap L37; null or missing unless all of: sun ≤ −18°, a
  trusted clock, an orientation (§4.8) and a non-null `sqm_mag`): the sky brightness in
  mag/arcsec² per sky cell, so light domes show with their direction and strength. A list
  of 48 values, each rounded to 0.01 and clipped to 14.00..23.00, or null. Cells are 16
  azimuth sectors × the 3 altitude bands of `cloud_map`, index = 16·band + sector; sector
  k (0..15) covers azimuth k·22.5° .. (k + 1)·22.5° (centred on k·22.5° + 11.25°, so that
  no sector straddles a `cloud_map` sector edge at 22.5° + m·45°), so each cell lies
  inside `cloud_map` cell 8·band + ((k + 1) // 2) mod 8. Measured on the frame scaled to
  960 px width, on linear values (§4.10; never a ratio of sRGB values). A cell's linear
  brightness L_cell is the median of its pixels inside the sky mask (§4.7), without clipped
  pixels and without pixels within 3 px of a detected star, each pixel corrected for
  throughput and pixel solid angle: divided by the twilight flat (§4.10) when there is
  one, which as a fit on the uniform sky already holds both (never divided by the solid
  angle again), else divided by the lens model's relative pixel solid angle
  Ω_px = sinθ / (r · dr/dθ) (§4.8) only, vignetting then left in. The night flat is never
  used: it would take out the brightening toward the horizon that the map is about. The
  cell is anchored to the same frame's `sqm_mag`:
  value = `sqm_mag` − 2.5·log10(L_cell / L_ref), with L_ref the linear mean of the
  unflattened frame over the sky mask, the statistic `sqm_mag`'s zero point was fitted on,
  so the map is approximate exactly like `sqm_mag` and consistent with it. A cell is null
  with fewer than 200 such pixels and when its centre is within 25° of a moon that is at
  least 25 % lit. `brightness_map_flat` (optional): `"twilight"` or `"geometry"`, which
  correction was used. Clouds are not left out: a cloud lit by a town is brighter, and
  the hub decides with `cloud_map` which cells were clear.
  Known limits: twilight brightens toward the horizon too and the flat's radial fit takes
  that in, so the low band reads systematically too dark with a twilight flat (to be sized
  against the lens geometry); without one, vignetting makes the outer cells too dark. The
  Milky Way raises the median of the cells it crosses: a single map is not meaningful, only
  the hub's night map, the median per cell over many frames while the Milky Way moves.
  `checks` (optional, null on older agents): the camera check of §7, `[{id, state, detail}]`
  (`allskyhub_protocol.CheckItem`, at most 30) without the light `hub`, with `state` `ok`,
  `warn` or `fail` and `detail` the German text of what to do. Ids are stable (`power`,
  `clock`, `disk`, `frames`, `mask`, `orientation`, `weather`, `heater`,
  `lightning_sensor`, `rain_sensor`); a reader shows an unknown id by its `detail`. The hub shows a setup
  card on the camera page while `frames`, `mask` or `orientation` is not `ok`, and any
  other `fail` as a warning there.
  `orientation` (null until solved, §4.8): `{north_deg, mirrored, solved_at, stars,
  rms_deg}`, and optionally `nights` (int ≥ 1, missing from older agents): the nights the
  lens was fitted over (§4.8 lens refit; 1 for a single frame). `north_deg` (0..360) is the image direction of north at the horizon, 0 = up,
  clockwise, like `direction_deg` in events; `mirrored` true means east is
  counter-clockwise from north (the usual view of a camera looking up). The azimuth of
  an image direction d is (north_deg − d) mod 360 when mirrored, else
  (d − north_deg) mod 360; exact at the horizon, approximate above it if the camera
  leans.
  `lens` (optional, may be missing from older agents): `{cx, cy, a1, a3, tilt_east_deg,
  tilt_north_deg, width, height}`, the fitted lens of §4.8 for drawing the sky onto the
  image (constellations on the public page); `width`/`height` 0 means the frame size is
  unknown and the lens must not be used.
  `flat` (optional, may be missing from older agents): `{source, at, max_gain, reason}` of
  §4.10, `source` `twilight`, `night` or null (no flat in use), `reason` the German text
  why none is used, else null.
  `observatory` (null unless observatory software is configured, §7.5): what the
  telescope next to the camera is doing, relayed from N.I.N.A.'s Advanced API (roadmap
  C15): `{source: "nina", at, connected, target, sequence, last_image, safe}`. `at` is
  when the agent last read it; `connected` false means N.I.N.A. did not answer, and then
  everything else is the last known state or null. `target` (string or null) is the
  current target's name; `sequence` `{name, progress}` with `progress` 0..1, or null;
  `last_image` `{at, filter, exposure_s, hfr, stars}`, or null; `safe` is what the
  camera's own safety monitor (§7.5) says, or null while it is off. Only these metadata
  are relayed, never N.I.N.A.'s images. `mount` (optional, missing from older agents;
  roadmap R5, Benjamin, 2026-12-04): `{ra_deg, dec_deg, at}`, where the telescope points,
  right ascension 0..360 and declination -90..90 in degrees as the mount reports them
  (normally of date), `at` when the agent read them; null while the mount is not
  connected, parked or not answering. With `telescope_alpaca_url` and no `nina_url`,
  `observatory` is `{source: "alpaca", at, connected, safe, mount}` and the rest null.
  `alpaca_error` (null, or `port_in_use` while `alpaca_enabled` is on but the Alpaca
  server could not start, §7.5).
  `capture_paused` (optional, default false): the owner paused capture (§4.1).
  `reboot_required` (optional, default false): system updates wait for a reboot (§8).
  `system` (optional, null or missing for old agents; Benjamin, 2026-11-30, so a security
  notice reaches only the cameras it concerns, §6.10): `{os, kernel, packages}`. `os` is
  `PRETTY_NAME` from `/etc/os-release` (at most 64 characters), `kernel` the running
  kernel's release (`uname -r`, at most 64), `packages` an object of installed Debian
  package name to its version as `dpkg-query` shows it (each at most 64 characters), only
  for the fixed list `openssl`, `libssl3t64` (`libssl3` before Trixie), `openssh-server`,
  `sudo`, `systemd`, `network-manager`, `avahi-daemon`, `polkitd`, `dnsmasq-base`,
  `nftables`, `python3`, `ffmpeg`, `rpicam-apps-lite`, `libusb-1.0-0` (the image's own and
  the base system's network-facing ones; packages not installed are left out; the list may
  grow, the hub ignores names it does not know). The agent reads them at start and then at
  most once an hour (unattended-upgrades change them, §8) and repeats the last value in
  every `status`. No other package list, no host names, no addresses.
  `memory` (optional, null or missing for old agents; Benjamin, 2026-12-04, after
  allsky-modules#445): `{total, available, swap_total, swap_used}` in bytes from
  `/proc/meminfo` (`MemTotal`, `MemAvailable`, `SwapTotal`, `SwapTotal − SwapFree`; the
  swap values 0 without swap), in every `status`. The hub and the local UI say "Die Kamera
  lagert Speicher aus – das bremst Aufnahme und Speichern." / "The camera is swapping
  memory, which slows down capture and saving." while more than 100 MB are swapped out
  and less than 15 % of the memory is available.
  `local_ui` (optional, null or missing for old agents; Benjamin, 2026-12-27):
  `{address, port, https}`, where the camera's local UI (§7) answers on the home network,
  so its owner finds the page: `address` the IPv4 address the camera uses toward its
  router, only when it lies in 10.0.0.0/8, 172.16.0.0/12 or 192.168.0.0/16 (else
  `local_ui` is null: no public address is sent), `port` the UI's port (the HTTPS one while
  §7.6 is on, `https` then true). Null while the UI does not listen on the network. The hub
  keeps only the last value (in the last status), shows it to the camera's owner alone,
  never to accounts the camera is shared with, on public pages or in the read API, and
  drops a value that breaks these rules. Without it the hub shows the mDNS name (§7.2).
  `waiting` (optional, null or missing while the camera captures): why it takes no frames
  yet, `{reason, since, message}`: `reason` `location` (setup has not given its place and
  time zone yet, §4.2) or `camera` (the camera failed to open or to capture 3 times in a
  row; it ends with the first good frame), `since` when that began (for `camera` the
  first failure of the row), `message` the camera's error text for `camera` (at most 200
  characters), else null. While waiting the device still sends `status` at its usual
  interval, with what it knows (`settings`, `time_trusted`, disk, uptime), `mode` from
  the sun's elevation and `exposure_us`, `gain` and `mean` 0, as a paused camera without
  a frame (§4.1), so the hub can tell a camera that waits from one that is gone (Benjamin, 2026-11-25: a newly
  paired camera without a place stayed silent for hours). The hub shows the owner what to
  do (`location`: finish the setup in the app; `camera`: the error) and the admin's
  camera list the reason.
  `adsb` (optional, null unless `adsb_url` is set): the owner's ADS-B receiver (§7.8).
  `update` (null until the updater ran, §8): `{state, version, at, code}` with `state`
  one of `up_to_date`, `downloading`, `waiting` (downloaded, waits for the day),
  `installing`, `installed`, `rolled_back`, `failed`; `version` the release it is about,
  `at` when that state was reached, `code` why it failed or rolled back (e.g.
  `unhealthy`, `checksum`, `bad_signature`, `no_space`, `incompatible`).
- `frame`: frame metadata (§4.4), with `bad` (§4.9) null, `dark` or `bright`; the image itself goes over HTTPS when the hub asks
  for it (§6.5, `upload_frame`).
- `event`: a detection (§6.4).
- `event_label` `{night_id, event_id, label, reason, at}`: the owner labelled a detection
  on the camera (§6.4 Labels).
- `aircraft` `{at, aircraft: [{hex, flight, lat, lon, alt_m, track_deg, speed_kn, seen_s}]}`:
  the aircraft the owner's own ADS-B receiver sees (§7.8), at most every 10 s while
  connected, only while `adsb_url` is set. `at` is when the agent read the receiver;
  `hex` the ICAO address (6 lowercase hex digits), `flight` the call sign or null, `lat`/
  `lon` in degrees, `alt_m` the barometric altitude in metres (null if unknown),
  `track_deg` (0..360) and `speed_kn` or null, `seen_s` how old the position is. Only
  aircraft with a position no older than 60 s and within 150 km of the camera, at most
  200, nearest first. Never stored by the hub beyond the matching window (§7.8).
- `night_deleted` `{night_id}`: the owner deleted a whole night on the camera (§7, archive maintenance); the
  hub deletes its copies of that night's frames, products and events too.
- `sky_log` `{night_id, samples}`: sky measurements of a past night, `samples` 1 to 200
  entries shaped like `status.sky` (their `night_id` the message's); a night goes in as
  many messages as it needs. Sent for nights the hub could not get them live (§6.7). The
  hub keeps them like those of `status.sky` (one per `at`, known ones skipped), drops
  samples of another night, from the future or more than two days from the night, and
  works out the night's numbers from the measurements again; what a night already has
  counted from its events stays (they may have expired on the hub since). A hub that does
  not know the message ignores it.
- `night_estimate` `{night_id, clear_hours, method}`: clear hours of a past night estimated
  from its timelapse (§5.1), `clear_hours` 0 to 24 or null (cannot be judged), `method` a
  short name of the procedure and its version. The hub stores it apart from measured
  values, one per night, the newest wins. A hub that does not know the message ignores it.
- `products`: the night and day products (§5.2) of one night id, `{night_id, products: [{kind,
  name, content_type, size, thumbnail, duration_s}]}` (`size` in bytes; `duration_s`
  only for the two timelapses, else null) with `kind` `keogram`, `startrails`,
  `timelapse`, `day_timelapse` or `day_keogram` (§5.2), `name` `keogram.jpg`,
  `startrails.jpg`, `timelapse.mp4`, `day-timelapse.mp4` or `day-keogram.jpg`, and
  `content_type` `image/jpeg` or `video/mp4`. Sent when a night's products have been
  built, and once after every (re)connect for the newest night that has products. Only
  existing products are listed; the files themselves go over HTTPS when the hub asks for
  them (§6.5, `upload_product`). At most 20 entries; kinds the hub does not know are
  skipped (§6.1).

### 6.4 Events

`{id, night_id, kind, start, end, confidence, has_image, imported, data}` with `kind` one of
`meteor`, `lightning`, `aurora`, `nlc`, `transient`, `satellite`, `clouds`, `sky_quality`.

- `id` is stable on the device: the kind without underscores and the UTC start, e.g.
  `meteor-20261008T214512Z`, with `-2`, `-3` … for further events of the same kind
  starting in the same second. A resent event has the same id; the hub upserts by it.
- `has_image`: the event has a picture, which the hub fetches with `upload_event` (§6.5).
- `imported` (default false): taken over from another program's records (§6.7, roadmap
  L18), not detected by the agent itself; never a push.
- `data` is a flat object of numbers, strings, booleans and nulls. Per kind:

| kind | keys |
|---|---|
| `meteor` | `length_px` (int, track length), `peak` (0..1, peak brightness of the track), `frames` (int, frames it appears in), `direction_deg` (0..360 in the image, 0 = up, clockwise, or null), `shower` (name of a shower, e.g. `Perseids`, or null), `shower_match` (how `shower` was found, below), `aircraft` (optional: the call sign, else the ICAO address, of an aircraft the camera's own receiver matched, §7.8, else null), `trail` (optional, the camera's verdict from the trail itself, §6.4 Trail verdicts; missing means `meteor`) |
| `lightning` | `area_frac` (0..1, part of the sky that lit up), `peak` (0..1, mean brightening of the lit area), `storm_flashes` (int, flashes in the last 30 min including this one), `storm` (string, `storm-` + UTC start of the storm like an event id; the same for all flashes of a storm, a gap of more than 30 min starts a new one) |
| `aurora` | one event per episode (below): `peak_index` (0..100, % of the searched band that is aurora-green in the best frame; the band is the low sky (2–36°) within 70° of the pole's azimuth once the camera has an orientation (§4.8), else the whole low ring of the image circle), `green` (mean green over red of those pixels, 8 bit), `frames` (int, candidate frames so far), `direction_deg` (0..360 in the image, 0 = up, clockwise, of the green's centroid; not a compass bearing), `ongoing` (bool), `image_rev` |
| `nlc` | one episode (below), only with an orientation (§4.8), sun −16° to −9°, in the NLC season (15 May – 20 August, in the south 15 November – 20 February; Benjamin, 2026-11-15: blue twilight in November looked like NLC), in the low sky (12–45°) toward the sun: `peak_index` (0..100, % of that band that is NLC-blue and structured, best frame), `blue` (mean blue over red of those pixels, 8 bit), `frames`, `direction_deg`, `ongoing`, `image_rev` |
| `transient` | one episode (below) per new point of light, §6.4 Transients: `ra_deg`, `dec_deg` (J2000, of its mean position), `mag` (estimated V magnitude from the photometric reference of `transparency_map`), `frames` (int, frames it was found in), `ongoing`, `image_rev` |

`meteor`, `lightning`, `aurora`, `nlc` and `transient` also carry `azimuth_deg` (0..360, compass, 0 = north,
90 = east) and `altitude_deg` (degrees above the horizon) of their position in the sky:
the meteor's midpoint, the centroid of the lit area, of the green or of the blue. The
agent computes them with the orientation (§4.8) valid when it saves the event, so they
stay right after a later re-solve; both are null while the camera has no orientation.

**Original frame** (Benjamin, 2026-10-15, roadmap L28). An event with a picture also names
the stored frame it was found in and where its picture lies in it, so the owner can judge it
in the whole sky: `frame` (that frame's name, §4.5, as for `upload_frame`) and `crop_x`,
`crop_y`, `crop_w`, `crop_h` (the picture's window in that frame's pixels, all four null
when the picture is the whole frame, as for lightning). An episode's (`aurora`, `nlc`)
`frame` is that of its current picture and changes with `image_rev`. Events without
`frame` (agents before this rule, imported events whose source does not name the frame)
have no original.

A `meteor` also carries the two ends of its track for triangulation between cameras
(roadmap C4): `start_azimuth_deg`, `start_altitude_deg`, `end_azimuth_deg`,
`end_altitude_deg` (same orientation and nulls as above) and `track_ordered` (bool). A
single frame does not show which way the meteor flew, so `start_*` is where it came from
only when `track_ordered` is true (known from several frames or from its shower's
radiant); otherwise the order is arbitrary. The meteor happened somewhere between the
event's `start` and `end`, which are the frame's exposure (up to a minute at night), so
the hub pairs meteors of two cameras by overlapping intervals and matching tracks, not by
a fixed time difference. The camera fills the track ends only while its clock is
synchronised (`time_trusted`, §4.4), otherwise they are null.

A `meteor` may also carry `track` (optional): its streak as 2–32 points
`[[azimuth_deg, altitude_deg], …]` along the streak's centre line, evenly spaced, from the
end in `start_*` to the end in `end_*`, and `track_rms_deg` (optional, 0–5): how far these
directions may be off, from the local fit of §4.8 when it succeeded, otherwise the
orientation's `rms_deg`. Like the ends, `track` is null while the clock is not trusted.
After a trial in which the hub only collects them (roadmap N1c), the hub fits the meteor's
plane through all points instead of both ends and weights the camera by `track_rms_deg`;
cameras without it pair as before.

A meteor's `shower` depends on `shower_match`:

- `radiant`: the camera has an orientation (§4.8). `shower` is the active shower whose
  radiant (drifting daily from its peak position) is above −5° altitude and lies within 6°
  of the meteor's path, extended along its great circle beyond either end; a meteor never
  crosses its radiant. If several fit, the closest wins. `shower` null means sporadic.
- `date`: no orientation. `shower` is the strongest shower active on that date, which the
  meteor may or may not belong to.
- null: no orientation and no shower active; `shower` is null too.

Events without `shower_match` (agents before this rule) are treated like `date`.

Some phenomena last minutes to hours (`aurora`, `nlc`). They are one **episode** event: it is
sent when the episode opens and sent again with the same id while it grows (at most
every few minutes) and once more when it ends, with `ongoing` false. `start` stays,
`end`, `confidence` and `data` change.

`image_rev` (int ≥ 1) is in `data` of every event whose picture can be replaced (an
episode's best frame). It is incremented whenever the picture changes; when a resent
event has a higher `image_rev`, the hub fetches the picture again. Events without it
keep their picture.

**Light source check** (roadmap L35, Benjamin, 2026-10-17). A lamp near the camera, such as
a neighbour's motion-sensor light, lights the same part of the sky again and again in its
own colour; lightning lights changing places in a bluish white. For each confirmed flash
the camera sums the added light, RGB of the frame minus RGB of the frame before, over the
lit area: the flash is "lamp-coloured" when green is at most 0.28 and blue at least 0.37
of the sum (the test camera's magenta LED light; lightning was about 0.30 and 0.35). A
lamp-coloured flash is a light source when an earlier lamp-coloured flash of the same
storm lit the same place: their lit areas overlap with IoU ≥ 0.3 on a 240 × 135 grid, or
their centroids are within 4 % of the frame width. Then both are, and every later such
flash of the storm. Colour alone or place alone is not enough: a distant storm lights the
same sector again and again, and a few real flashes look lamp-coloured. Setting
`lightning_light_source`: `label` (default), `drop` or `off`. With `label` the flash stays
a `lightning` event with the automatic label `false_positive`/`other`, detail `Lichtquelle
in der Nähe`, and still counts in `storm_flashes`; with `drop` it is no event at all and
neither starts nor extends a storm; `off` does not check. On the test camera's nights this
caught 72 of 249 lamp flashes and none of 213 real ones; the rest of the false storms were
drifting cloud edges lit by sky glow, which this check does not address.

**Clear sky check** (Benjamin, 2026-11-15). Lightning lights up clouds or the horizon, not
a small patch of clear sky: a flash whose frame has a `cloud_cover` (§6.3) of at most 0.1,
whose lit area is below 5 % of the sky and whose centre is above about 20° (within 0.78 of
the image circle's radius; a storm below the horizon lights a strip just above it) is no
event at all and neither starts nor
extends a storm (233 such flashes in a week on his camera, all at 0 % cloud, none confirmed
by the satellite, §7.10). Without a cloud cover the flash counts as before.

Events are sent when detected and, after every (re)connect, again for the current
night (§6.7).

**Labels** (Benjamin, 2026-10-13). The owner can mark a detection as `confirmed` or as
`false_positive` with a `reason`: `aircraft`, `satellite`, `artifact` or `other`
(null). A label is `{night_id, event_id, label, reason, at}`, `label` null removes it,
`at` is when it was set; the newer `at` wins. Labels set in the local UI go to the hub as
`event_label` (§6.3), sent when set and, after a reconnect, for every label set while
offline; labels set on the hub go to the camera with the command `label_event` (§6.5),
again after every `hello` until acknowledged. The camera keeps them in
`<data>/events/<night>/labels.json`. A false positive is never deleted: lists hide it
unless asked, and it counts nowhere (night and month statistics, the morning summary,
pushes still to come, exports, triangulation, MQTT counts). Labels do not change the
detectors.

A label can also be set automatically (roadmap H3, §7.8): then it carries `auto: true` and
`detail`, a short text such as the call sign and ICAO address (`"DLH4AB 3c6444"`); both are
optional, default `false` and null, and only an automatic label has them. An automatic label
never replaces a label set by the owner, any label set by the owner replaces an automatic
one whatever its `at`, and between two automatic labels the newer `at` wins (a named
satellite or aircraft from a catalogue replaces the camera's own trail verdict). The UIs
show an automatic label as such ("automatisch: Flugzeug DLH4AB") with one click to undo
it; undoing sets `label` null by the owner, which stays.

**Trail verdicts** (roadmap L25, Benjamin, 2026-10-13; a port of the checks of his Allsky
module Meteor Detection). The camera keeps every streak its meteor detector finds as a
`meteor` event with picture, also those it judges not to be a meteor, and says why in
`data.trail`:

| `trail` | meaning | automatic label |
|---|---|---|
| `meteor` | nothing speaks against a meteor | none |
| `moving` | the streak continues in the frame before or after, moved along its own direction (a satellite or an aircraft) | `false_positive`/`other`, detail `bewegtes Objekt` |
| `circle` | it lies on one great circle (within 1.2°) with a streak of the frame before or after (needs an orientation, §4.8) | as `moving` |
| `repeat` | three or more streaks at the same place (within 55 px) in the 25 min before (hot spot, bloom) | `false_positive`/`artifact`, detail `wiederkehrend` |
| `star_trail` | short and parallel to the stars' motion there (needs an orientation) | `false_positive`/`artifact`, detail `Sternspur` |
| `star` | short, on a catalogue star down to magnitude 5 (scintillation; needs an orientation) | `false_positive`/`artifact`, detail `Stern` |
| `glare` | a radial spike next to a saturated light (moon, lamp) | `false_positive`/`artifact`, detail `Blendung` |
| `dashed` | its brightness along the track is broken into ten or more dashes (blinking aircraft lights, a tumbling satellite) | `false_positive`/`aircraft`, detail `blinkt` |
| `fragmented` | five or more pieces in line beyond its ends | `false_positive`/`other`, detail `Bruchstücke` |
| `edge_glow` | both ends within 50 px of the sky mask's edge, at least 80 px long and broad (elongation under 10) | `false_positive`/`artifact`, detail `Randleuchten` |

The checks run in this order, as in the Allsky module, and the first that applies is the
verdict; the thresholds are the module's (in pixels of the stored frame; the glare check
scales with the frame size), `star` and `star_trail` only for streaks up to 130 px. A streak
without its disappearance at the same place in the next frame (flicker), one whose light
is there in the frames before and after too (a drifting star) and every streak of a
cloudy or twinkling frame are dropped without an event, as before. The camera sets the
automatic label when it saves the event and sends it as `event_label` (§6.3).

The pieces of one moving object (`moving` or `circle`) in frames at most 150 s apart
(one frame may be missing), each at the same place (a drifting contrail) or continuing the
previous piece along its trail (the move within 25° of the trail's axis) and onward (not
back against the last move), are one event (Benjamin, 2026-10-13); one event spans at most
10 minutes, a later piece starts a new one (Benjamin, 2026-10-15: separate objects along one
airway were chained into passes of up to 38 minutes that no aircraft or satellite fits): it is sent again with the same id as it grows, `end` and
`data.frames` grow, `end_*` is the end of the newest piece farther from `start_*`, and the
picture stays the first piece's. At most 300 non-`meteor`
events are kept per night (a growing one counts once); beyond that they are only counted in the log. Nothing is deleted:
the owner sees them with "Aussortierte zeigen" and can label any of them a meteor.

**Transients** (roadmap L27): a new star-like point of light that stays fixed among the
stars, such as a nova or a bright comet's head. It needs an orientation (§4.8) and the
photometric reference of `transparency_map`, sun ≤ −15° and a trusted clock. On each
measured frame the camera takes the detected stars (the same detection as `stars`) above
20° altitude, at least 50 px inside the sky mask's edge, and estimates their magnitude with
the reference. A candidate is one of magnitude 3.5 or brighter with, within 0.5°, none of:
a Hipparcos star to Vmag 7.0 or a Hipparcos variable whose brightest magnitude (Hpmax)
is 4.0 or brighter, a planet Mercury to Saturn, the moon. It becomes a `transient` event
when the same position (within 0.3° in RA/Dec) is a candidate in at least 10 frames over
at least 20 minutes of the same night: in that time the sky turns by 5°, so a hot pixel or
a lamp, fixed in the image, and a satellite or an aircraft, moving faster than the stars,
never make one. Its picture is a crop of 300 × 300 px around it from the best frame. The
event is an episode: sent again as more frames find it, `ongoing` false after 30 minutes
without it. At most 3 per night; `detect_transient` `off` runs no check, `low`/`high` move
the magnitude limit to 3.0/4.0. The hub decides what is worth a push (roadmap H7).

**Overflights** (Benjamin, 2026-10-15, roadmap L29). Meteor events whose `trail` is
`moving`, `circle` or `dashed`, or whose label (automatic or the owner's) has the reason
`aircraft` or `satellite`, are overflights. The local UI and the hub list them per night
under "Überflüge", apart from the meteors and from "Aussortierte", grouped as Satelliten,
Flugzeuge and Unbekannt: time (`start`–`end`), path across the sky from `start_*` to
`end_*` as compass points and altitudes (if known), picture and original frame, and the
name from the label's `detail` (a satellite's name and NORAD number, an aircraft's call
sign). On the hub a list longer than 10 rows gets a search field (name, call sign, type,
direction) and shows its first 10 rows until "Alle zeigen" (Benjamin, 2026-10-19); the
same holds for "Am Tag" (§7.8). The night's summary counts them ("23 Überflüge: 6 Satelliten, 3 Flugzeuge,
14 unbekannt"); they still count nowhere as meteors. The camera shows the names it got
from the hub with `label_event`; without the hub only its own verdicts. Overflights are
found by the meteor detector and therefore only at night.

### 6.5 Hub → device

`command`: `set_settings`, `focus_mode` (`{on: bool}`, §7), `restart`, `update`,
`upload_frame`, `upload_product`, `upload_event`, `local_access`, `label_event`. Each command is acknowledged with `ack` or `error` (`code` one of
`not_found`, `invalid_args`, `unsupported`, `failed`).

**`set_settings`** with a partial object of keys from `settings_schema` (§6.9), for
example `latitude` and `longitude` (both or neither), `timezone` (IANA), `camera`
(`auto`, `zwo-asi678mc`, `rpi-hq`, `sim`), `day_delay_s` and `night_delay_s` (0..3600 s
between frames). Only the given keys change: a key that is left out keeps its value, and
`null` resets a `nullable` setting ("not set"). An unknown key or a value the schema does
not allow changes nothing and is answered with `error` `invalid_args`, whose `message`
names the fields, comma-separated. The device validates; the hub may check against the
schema first to show errors at once. On success the device stores the settings, answers `ack` and restarts its
capture with them; its WebSocket reconnects within about 15 s.

**`upload_frame`** `{night_id, name, variant}` with `variant` `full` (default) or
`thumb`: the device uploads that image with
`PUT /device/v1/frames/{night_id}/{name}?variant=<variant>` (`image/jpeg`) and then
answers `ack`. If the frame no longer exists (retention, §4.5) it answers `error` with
`not_found`. The hub decides what to fetch and how often, for example the latest image
at most every few minutes, thumbnails for the app's gallery, and every frame in full
while someone watches the live view. The device needs no upload policy of its own.

With `variant` `linear` (§4.15, draft) it uploads the frame's linear file instead
(`image/png`, streamed with `Content-Length`), deletes that file after the hub's 204 and
then answers `ack`; `not_found` if the frame has no linear file (any more), and an older
device answers `invalid_args`. A hub fetches linear frames only for cameras it was told
to stack for (a switch per camera, at first set by the hub's admin), one at a time, and
only frames whose `frame` message said `linear: true`.

**`upload_product`** `{night_id, name, variant}`, `variant` as for `upload_frame`: the
device uploads that night product (§5.2) with
`PUT /device/v1/products/{night_id}/{name}?variant=<variant>`, streamed with
`Content-Length`; the content type is the product's (`image/jpeg` or `video/mp4`) for
`full` and `image/jpeg` for `thumb` (the timelapse's thumbnail is a frame from the
middle of the night). Then it answers `ack`, or `error` with `not_found` if the product
does not exist (any more). The hub decides what to fetch, for example every thumbnail
right away and the full product when someone opens it.

**`upload_event`** `{night_id, event_id, variant}`, `variant` as for `upload_frame`: the
device uploads the event's picture with
`PUT /device/v1/events/{night_id}/{event_id}?variant=<variant>` (`image/jpeg`), then
answers `ack`, or `error` with `not_found` if the event has no picture or it is gone.

With `variant` `original` (roadmap L28) it uploads the whole frame named by the event's
`frame` (§6.4) in full size instead, and answers `not_found` once retention (§4.5) removed
that frame; an older device answers `invalid_args`. The hub fetches the original right away
for every event that is not a false positive and keeps it with the event's full picture;
for a false positive, overflights included, only when someone opens the event, while the
camera still has the frame. Both UIs show the event's picture and, one click away, the
original frame with the picture's window outlined (for lightning, the lit area's centroid
marked).

**`local_access`** `{verifier}`: the verifier of the camera's offline code (§7.4), a PHC
string `$argon2id$v=19$m=19456,t=2,p=1$<salt>$<hash>`, or `null` to remove it. The device
answers `error` `invalid_args` for any other algorithm and for parameters below m=19456,
t=2 or above m=65536, t=10, p=4 (more would cost the camera's memory or minutes per try).
The camera runs one check at a time and counts a try before it runs. The device
stores it (replacing an older one), drops all local sessions that were opened with the
offline code, and answers `ack`. The hub sends it when the owner creates or removes the
code and, until the device has acknowledged it, again after every `hello`. The hub never
stores the code itself, only the verifier until it is delivered.

**`label_event`** `{night_id, event_id, label, reason, at}` (§6.4 Labels): the device
stores the label unless it has a newer one for that event and answers `ack`, or `error`
`not_found` if it does not know the event. An older device answers `unsupported`; the
hub keeps the label for itself.

**`update`** (no arguments; Benjamin, 2026-12-27): the owner asks for a newer version now.
The device leaves the request `now` for its updater (§8), the same as the button in the
local UI, and answers `ack` at once; `not_found` if it has no updater, and an older device
answers `unsupported`. The hub names no version and no address: the updater still takes
only a newer version, correctly signed, from the release channel. How it went is in
`status.update` (§6.3). The hub sends it only for the camera's owner, never by itself.

### 6.6 Device HTTP endpoints

All bodies are JSON (models in `packages/protocol`, `allskyhub_protocol.device_api`)
except the image upload.

| Endpoint | Auth | Body → answer |
|---|---|---|
| `POST /device/v1/challenge` | none | `{device_id}` → `{nonce, expires_in}` |
| `POST /device/v1/register` | signature (`register`) | `{public_key, profile, agent_version, nonce, signature}` → `{device_id, paired, pairing_code?, expires_in?}` |
| `POST /device/v1/token` | signature (`token`) | `{device_id, nonce, signature}` → `{access_token, token_type: "bearer", expires_in, hub_keys}` |
| `GET /device/v1/ws` | bearer | WebSocket (§6.1) |
| `PUT /device/v1/frames/{night_id}/{name}?variant=` | bearer | `image/jpeg`, or `image/png` for `linear` (§4.15) → 204 |
| `PUT /device/v1/products/{night_id}/{name}?variant=` | bearer | `image/jpeg` or `video/mp4` → 204 |
| `PUT /device/v1/events/{night_id}/{event_id}?variant=` | bearer | `image/jpeg` → 204 |
| `GET /device/v1/public` | bearer | → `{enabled, url, profile}` (§6.8) |
| `PUT /device/v1/public` | bearer | `{enabled?, profile?}` → `{enabled, url, profile}` (§6.8) |

Errors are HTTP status codes with `{"detail": "..."}`: 400 invalid body, 401 bad
signature, nonce or token, 403 device not paired (token), 404 unknown upload (the hub
did not ask for this frame), 413 image too large, 422 invalid public profile (§6.8),
429 rate limited (with `Retry-After`).

### 6.7 Offline behaviour

The device does not queue uploads or WebSocket messages while the hub is unreachable;
capture and storage go on (§1, goal 4). After reconnecting it sends `hello`, a fresh
`status`, the newest night's `products` and the current night's `event`s, and the hub
requests whatever it wants with `upload_frame`, `upload_product` and `upload_event`.

**Imported nights.** After the agent took over another program's pictures (roadmap L18),
it announces each imported night once: its `products` and its `event`s (with
`imported: true`, §6.4), one night per second, carried on across reconnects until all are
through. Frames of imported nights stay on the camera (local UI, §7). The hub stores them
like any other night (upsert per night and name or id) and never sends a push for an
imported event. With them goes the night's sky log (`sky_log`, §6.3), if the import
brought one (§5.1): without it the hub has no clear hours and no sky brightness for the
night, and statistics and the year in review leave it out (Benjamin, 2026-12-15).

**Sky logs of past nights.** The first time an agent with this rule runs, it queues every
stored night that is over and has a sky log, and sends their `sky_log`s the same way
(one night per second, after the imported nights, across reconnects), nothing else of
them: nights imported before this rule and nights the camera spent offline reach the
hub's statistics too. The year in review counts a night of which the hub has only
products (no measurement, no event) as a night recorded; its other numbers have
nothing from it.

**Estimated nights.** Estimates (§5.1) are sent once per night, like the sky logs of past
nights (one night per second, across reconnects). Measured clear hours always take
precedence: the hub shows an estimate only for a night without any. Wherever an estimate
is shown or is part of a sum, it is marked "geschätzt" / "estimated", in the year in
review, the statistics, the shared card, the app and exports. Estimates are never used in
comparisons with other cameras, network figures, sky brightness trends or pushes. A night
that cannot be judged shows "keine Angabe" / "no data" and adds nothing to a sum.
(Benjamin, 2026-12-16)

An import takes over one camera; if the other program's records hold several, the user
picks one. A timelapse that is not H.264 MP4 (§5.2) is left out, not transcoded
(Benjamin, 2026-10-13).

### 6.8 Public page

Each camera can have a public page on the hub (`/sky/<slug>`, off by default). The owner
manages it in the hub's web UI and, through these endpoints, in the camera's local UI
(§7.4). The hub is the only place it is stored; the last write wins.

`GET /device/v1/public` → `{enabled, url, profile}`: `url` is the page's address or
`null` while it is off. `PUT /device/v1/public` with `{enabled?, profile?}`: `enabled`
switches the page (switching off makes the old address invalid at once; switching on
again gives a new one); `profile`, if given, replaces the whole profile, and missing
fields take their defaults. A `PUT` with only `profile` leaves `enabled` and the address
unchanged, and one with only `enabled` leaves the profile unchanged. The answer is the new
state.

`profile`: `title` (≤ 100 characters), `location_label`, `camera`, `lens`, `computer`,
`owner` (each ≤ 200), `notes` (≤ 2000), all strings, empty = not shown;
`show_coordinates` (bool, default false: the coordinates appear rounded to 0.1°);
`sections`: `{live, loop, archive, events, sky, aurora}`, booleans, default true, and
`observatory` (§7.5), default false, and `aircraft`, default true, without effect since
2026-12-26: a public page never shows aircraft, satellites or weather balloons, as their
known positions against the image would give the camera's exact place away (Benjamin,
2026-12-26); the key stays valid for older cameras and apps. What else the page draws or
computes from the place uses a rounded one (0.1° or coarser). An
unknown key, a wrong type or a text that is too long is answered with 422 and a German
sentence in `detail` that the local UI shows as it is. Models: `PublicProfile`,
`PublicState`, `PublicUpdate` in `allskyhub_protocol.device_api`.

### 6.9 Settings schema

The device describes its settings in `hello.settings_schema`, a list in display order.
The hub's web UI, the app and the local UI (§7) render their settings forms only from
this list, so a new setting needs a new agent but no new hub or app. The hub keeps the
newest schema per device; while a device is offline its last schema and `status.settings`
are shown read-only.

Each entry:

| Field | Meaning |
|---|---|
| `key` | name in `status.settings` and `set_settings`, `^[a-z][a-z0-9_]{0,39}$` |
| `type` | `number`, `int`, `bool`, `choice`, `string` or `location` |
| `label` | label, ≤ 60 characters |
| `group` | section heading, ≤ 40 characters; entries of one group are shown together, groups in order of first appearance |
| `help` | optional sentence under the field, ≤ 300 characters |
| `unit` | optional unit shown after the value (`s`, `ms`, `%`, `°`), ≤ 10 characters |
| `min`, `max`, `step` | `number` and `int` only, optional; values outside `min`..`max`, NaN and infinity are `invalid_args`; `step` is only a hint for the form and not checked |
| `choices` | `choice` only: `[{value, label}]`, `value` a string, `label` a text as above |
| `max_length` | `string` only, default 200 |
| `nullable` | the value may be `null` ("not set": the device's default, which `help` names and which can be lower than `max`, e.g. 60 s for `night_max_exposure_s` with `max` 300); default false |
| `write_only` | a secret such as an API key; default false. `status.settings` never contains it, only `<key>_set` (bool). Forms show an empty password field with "gesetzt" or "nicht gesetzt"; an empty field leaves the value as it is, `null` in `set_settings` deletes it |

**Texts** (`label`, `group`, `help`, `choices[].label`) are either a string, which is
German, or `{"de": "...", "en": "..."}` with `en` optional. Forms show the user's language
and fall back to German.

**A usable schema** has every key once and no `latitude` or `longitude` entries of its own
(they belong to `location`). The hub checks this (`schema_problems`) and keeps the
previous schema of the device if the new one is not usable.

Values in `status.settings` and `set_settings`: JSON number for `number`, integer for
`int`, boolean for `bool`, one of the `choices` values for `choice`, string for `string`.
`location` is the one compound type: the entry has the key `location` and stands for the
two keys `latitude` (−90..90) and `longitude` (−180..180), which are reported and set
together as before; the forms show it as a map with a coordinate field.

`settings_schema` may be empty for an old agent; the hub then shows the fixed fields
listed under `set_settings` (§6.5) and checks them with `SetSettingsArgs` only, not with
`invalid_settings`. The hub must accept `settings_schema` and further keys
in `status.settings` before agents send them (deploy the hub first). Models and checks:
`SettingSpec`, `SettingChoice`, `SettingType`, `LabelText`, `GroupText`, `HelpText`,
`localized`, `schema_problems` and `invalid_settings` in `allskyhub_protocol.models`.


### 6.10 Security notices (draft, hub only)

The hub's admin can send a security notice in German and English to the owners and
camera admins of affected devices: once by push and e-mail, whatever notifications they
chose, and on their home page until closed (Benjamin, 2026-11-30, after AllskyTeam/allsky
discussion #5457). A notice affects all devices, our cameras or SharedSky stations, and
may narrow that down:

- cameras: agent version below a given one (from `hello`);
- cameras: a package from `status.system.packages` (§6.3) below a given Debian version,
  compared by Debian's rules (epoch, upstream, revision; `~` sorts before everything);
  a camera without `system` (old agent) counts as affected, a camera that reports
  `system` without that package as not affected;
- stations: their software (§10).

Nothing in this section changes the device protocol beyond the optional `system` field;
a notice never sends a command to a camera.

### 6.11 A night photo without stars (proposal, 2027-01-02, hub only)

In the large view of an archived night frame (`mode` `night`, the full picture on the hub)
the button "Ohne Sterne" shows the photo without its stars; a second click shows the photo
again. Everybody who sees the camera's archive has it; the public page does not.

- *What goes.* Small, round points of light: 4.5 times above the noise around them, at most
  60 px long at 3840 px width and about as wide as long, with their light around them (7 to
  75 px, by brightness). Each place is filled from its surroundings, with the grain of the
  photo beside it. Star clusters and small galaxies go with the stars.
- *What stays.* Every other pixel. Trails, branches and clouds are no points. Within 7° of
  the moon's place, worked out from the frame's time, the camera's place and its
  orientation at that time (§4.8), and within 150 px of a large bright light nothing is
  taken out. Without a place or an orientation, large points stay, as one may be the moon.
- *Nothing is kept.* The hub works the picture out when asked, one at a time and with at
  most four requests waiting (then 503), and does not store it. The photo in the archive
  stays as it is, "open original" always opens the photo, and no measurement uses the
  picture without stars. The camera and the protocol do not change.

## 7. Local web UI

A small mobile-first page served by the agent on the local network (default port 8080,
plain HTTP): live image, status, focus helper and, while unpaired, the pairing code. It
also works without any hub.

**Focus mode.** Shows a sharpness score (variance of the Laplacian on the central crop,
higher is sharper), the best value since focus mode started, and a 1:1 crop of the
centre. When there are stars it also shows, and leads with, the star size: the median
half-flux radius (HFR, px, lower is sharper) of up to 25 unsaturated stars in the
central quarter of the short side, smoothed over the last 5 frames (from 5 on without
the smallest and largest), the best value since focus mode started, the number of stars,
the HFR toward the edge (median of four crops at 62 % of the radius, so a tilted lens or
a soft edge shows) and its course over the last 60 frames. With fewer than 3 stars (day,
clouds) the HFR is empty and the sharpness score remains. The idea comes from Zenivo
(MIT); motor focus is not offered, the curated lenses are focused by hand. Frames are not stored, follow each other without delay, and exposure is capped
at 2 s with the rest moved into gain (§4.3), so feedback comes every few seconds even at
night. The hub switches it with the `focus_mode` command, args `{on: bool}` (§6.5).

**Setup API** for the app's onboarding (§6.2 step 3); the app polls it about every 2 s
until `paired` is true:

`GET /api/setup` → `{device_id, hub_url, profile, agent_version, paired, pairing_code,
expires_in, connected, setup_mode, last_error, location_set, timezone, camera}`, where `pairing_code` is the raw 6-character code (no hyphen)
or `null` once paired or before the first registration, `expires_in` counts down in
seconds, and `connected` says whether the WebSocket to the hub is open.

Before pairing the local UI has no authentication and is meant for the local network
only; setup mode (§7.1) stays limited to it. After pairing it needs a local login
(§7.4).

**Language and units.** `language` (`de` default, `en`) and `temperature_unit` (`c`
default, `f`) change only how the local UI shows texts and temperatures; the protocol
stays in °C. Setting texts are already `{de, en}` (§6.9).

**Overlay** (roadmap L11). The owner arranges what is drawn over the image: for each of
the four corners a list of fields from `time`, `date`, `exposure`, `gain`,
`sensor_temp`, `sun`, `moon`, `cloud_cover`, `sqm`, `stars`, `mode` and up to two own
text lines (≤ 60 characters each, e.g. the station's name), a size (`small`, `normal`,
`large`) and whether to draw the compass and the constellations. It is kept in
`<data>/overlay.json` (`GET/POST /api/overlay`), the same for every browser, and used
for the live image, the lightbox and "save with overlay". It is still only drawn over
the image, never into stored frames.

**Archive maintenance.** The owner can delete a whole night except the current
one (`POST /api/nights/<id>/delete`, after a confirmation in the UI); the agent removes
the folder and its events and sends `night_deleted` (§6.3), again after a reconnect if
the hub was not reachable.

**Camera check.** `GET /api/check` lists checks, each `{id, state, detail}` with `state`
`ok`, `warn` or `fail`: power (no under-voltage), clock synchronised, free disk, frames
coming, sharpness against the best seen, sky mask learned, orientation solved, hub
connected. The UI shows them as a traffic light with what to do. Until the light for frames,
sky mask and orientation is green, the live page shows these three as "Erste Schritte"
with a link to the whole check (Benjamin, 2026-10-17). The same list without `hub`
goes to the hub in `status.checks` (§6.3).

### 7.1 Setup mode

The camera opens its own Wi-Fi network for setup:

- **When:** on start without any configured Wi-Fi and without Ethernet, or when the
  configured Wi-Fi has been unreachable for 2 minutes and there is no Ethernet.
- **Network:** Wi-Fi `allskyhub-XXXX` with WPA2-PSK, where `XXXX` is the first four
  characters of the device id in upper case, and the camera's **setup key** as passphrase
  (Benjamin, 2026-10-13: an open network let anyone nearby read the home Wi-Fi password
  or set the camera up first). The camera is `10.42.0.1`, hands out addresses by DHCP
  and answers every DNS query with `10.42.0.1` (captive portal). The local web UI is at
  `http://10.42.0.1:8080/`; port 80 redirects there.
- **End:** after the camera has joined a network, or after 15 minutes without a request.
- **Setup key:** 12 characters from the pairing alphabet, shown as `XXXX-XXXX-XXXX` (the
  passphrase is the 12 characters without hyphens). It lives in
  `/boot/firmware/allskyhub-setup-key.txt` and stays there; the camera makes a random one
  on first boot if the file is missing or unusable. A camera that is sold carries it on a
  label as the standard Wi-Fi QR code `WIFI:T:WPA;S:allskyhub-XXXX;P:<key>;;`, which the
  phone's camera and the app both read; the app also takes it typed. Whoever flashes the
  image can write the file before the first boot (any 12 characters from the alphabet),
  read the made one from the SD card, or skip the setup network with a setup file (§7.3).
  `GET /api/setup` never shows it.
- **QR code:** the ZXing Wi-Fi format, fields in any order, `H:` optional; the camera
  writes exactly `WIFI:T:WPA;S:allskyhub-XXXX;P:<12 characters>;;`. The app accepts `\`
  escapes (`\\`, `\;`, `\,`, `\:`, `\"`) when it reads one, although the camera's SSID
  and key never need them, and only `T:WPA` with an SSID starting `allskyhub-`. A camera
  with an agent from before this rule opens its setup network without a key; the app
  joins such an open `allskyhub-XXXX` network without asking for a key and shows that
  this camera should be updated.

Endpoints, only reachable from the setup network:

| Endpoint | Body → answer |
|---|---|
| `GET /api/setup` | as in §7, plus `setup_mode: true` and `last_error` |
| `GET /api/wifi/networks` | → `[{ssid, signal, secure}]`, strongest first, hidden networks left out |
| `POST /api/setup/network` | `{ssid, password?, country, hub_url?, latitude?, longitude?, timezone?}` → `202 {will_join: ssid}` |

- `country` is the ISO 3166 code for the radio rules (set by a root helper of the image before joining); `hub_url` overrides the configured
  hub (default `https://allskyhub.org`) and must be `https` (`400` otherwise; the token
  for the hub must never go over plain `ws`). The SSID and the password must not contain
  control characters.
- `latitude` and `longitude` (degrees, both or neither) and `timezone` (IANA name, e.g.
  `Europe/Vienna`) come from the phone. The camera needs the location for day and night
  (§4.2) and the time zone for its night folders (§4.5); it only starts capturing once it
  has a location. They are stored with the camera's settings once it has joined.
- After answering `202` the camera leaves setup mode and joins the network. If that fails
  it opens the setup network again and `/api/setup` reports `last_error` as
  `wifi_auth`, `wifi_not_found` or `no_internet` (otherwise `null`).
- The Wi-Fi password is stored only in the system's network configuration, never in
  logs and never sent to the hub.
- **Paired cameras.** Setup mode also starts on a paired camera (its Wi-Fi gone for 2
  minutes). Then `GET /api/wifi/networks` and `POST /api/setup/network` need a local session
  (§7.4), like everything else; `GET /api/setup` stays open. In the setup network there is
  no internet, so only the offline code works. Without a session nobody nearby can move
  the camera to another network or another hub. A camera without an offline code can be
  reached again on its old network, through Ethernet or with a setup file (§7.3).
- **Another Wi-Fi from the normal network** (roadmap L13): where the agent manages the
  network, the local UI can also switch the Wi-Fi without setup mode: `GET /api/network/wifi`
  (as above) and `POST /api/network/wifi` with `{ssid, password?, country}` only, never
  hub or location, the same checks, `202 {will_join}`, and the same fallback to setup mode
  if joining fails. Once paired both need a local session (§7.4).

### 7.2 Discovery

On every network the camera announces itself by mDNS: host name `allskyhub-xxxx.local`
(same four characters, lower case) and the DNS-SD service `_allskyhub._tcp` on the local
web UI's port with the TXT records `id=<device id>` and `v=1`. After sending the network,
the app rejoins the home Wi-Fi, browses `_allskyhub._tcp`, picks the entry whose `id`
it saw in setup mode, and goes on polling `/api/setup` there until `paired` is true.
Typing the camera's address is the fallback.

### 7.3 Setup file

For setting up without the app (and for cameras on Ethernet with a fixed hub): a file
`allskyhub-setup.json` on the SD card's boot partition (`/boot/firmware/`):

```json
{"allskyhub_setup": 1, "wifi": {"ssid": "Home", "password": "secret"},
 "wifi_country": "AT", "hub_url": "https://allskyhub.org",
 "location": {"latitude": 50.04, "longitude": 10.39}, "timezone": "Europe/Vienna",
 "camera": "auto"}
```

All keys except `allskyhub_setup` are optional. `hub_url` must be `https`. `camera` is `auto` (default: a ZWO
camera if one is connected, else a Raspberry Pi camera), `zwo-asi678mc`, `rpi-hq` or `sim`
(a simulated camera, for testing an image without a camera). The file is read once at
boot, applied (Wi-Fi as a NetworkManager connection, country, hub, location, time zone,
camera) and deleted. An unusable file is renamed to `allskyhub-setup.failed.json` and not tried
again.

### 7.4 Local login

**Addresses** (security review, Benjamin 2026-10-13). Against DNS rebinding the local UI
answers only requests whose `Host` (without port) is an IP address, `localhost`, a name
ending in `.local`, a name without a dot (a short name from the home router), or one of
the names in the setting `local_hostnames` (a list of host names, default empty, e.g.
`allsky.fritz.box`); also every request in setup mode (the setup network has no other
sites) and every request from 127.0.0.1 or ::1 (a reverse proxy on the same machine,
like the one for a public domain). Any other `Host` gets `421` with a short page that
names the setting. A browser `POST` whose `Origin` is not the address the UI was reached
under is refused with `403` (cross-site request forgery); requests without `Origin`
(the app, scripts) are not affected. No page may be framed (`X-Frame-Options: DENY`).

**Unpaired**, nothing changes: no login, unless the camera still has the offline code of
its last pairing (see Unpairing below). **Paired**, every page and API of the local UI
needs a local session, except `GET /api/setup` (no secrets; the app's onboarding polls
it), `GET /api/health` (version and frame count for the updater and the watchdog, §8),
the login routes below and the static files. There are two ways to log in; both
open the same session.

**A: with the allskyhub account (single sign-on through the hub).**

1. The agent creates a nonce (32 random bytes, base64url), keeps it with the time it was
   made (monotonic clock) for 5 minutes, sets it as cookie `ash_login_nonce` (HttpOnly,
   SameSite=Lax, Max-Age 300) and redirects to
   `<hub>/cameras/<device_id>/local-login?return=<base>&nonce=<nonce>`, where `<base>` is
   the absolute URL under which the browser reached the local UI, ending in `/` (for
   example `https://cam.example.org/hub/`). The agent builds it from the `Host` header and
   the connection's scheme. Only when the connection comes from 127.0.0.1 or ::1 (a
   reverse proxy on the same machine) does it take the scheme from `X-Forwarded-Proto`
   and a path prefix from `X-Forwarded-Prefix`. Without a prefix header the path is `/`.
2. The hub requires a web login (and returns to this step afterwards) and that the
   camera belongs to the account; otherwise 404. `return` must be an absolute `http` or
   `https` URL without user info, query or fragment, at most 500 characters. The hub
   shows the camera's name and the target origin and asks for confirmation (any origin is
   allowed, since cameras sit behind addresses the hub cannot know).
3. After confirmation the hub navigates the browser top-level to
   `<base>local-login/callback#assertion=<assertion>`. Because it is in the fragment, the
   assertion reaches no server and no log. The agent answers this GET with a small page
   whose own script reads the fragment, removes it with `history.replaceState` and sends
   it same-origin as a form `POST` to `<base>local-login/callback` (field `assertion`).
   That request carries the `SameSite=Lax` nonce cookie. A cross-site POST from the hub
   would not carry it.
4. The assertion is `<payload>.<signature>`: `payload` is the base64url-encoded JSON
   `{kid, aud, sub, nonce, iat, exp}` (`aud` the device id, `sub` the user id, `iat` and
   `exp` Unix seconds, `exp` at most 60 s after `iat`); `signature` is base64url of the
   Ed25519 signature with key `kid` over the UTF-8 bytes
   `allskyhub-v1\nlocal-login\n<payload>`.
5. The agent accepts it if `kid` is in its hub keys (§6.2), the signature is valid, `aud`
   is its own id, `nonce` equals the cookie and a nonce it made less than 5 minutes ago
   (each nonce once), and, if its clock is trusted (§4.4 `time_trusted`), `exp` has not
   passed. It then opens a session.

**B: offline code**, for when the hub cannot be reached. In the hub's web UI the owner
creates a code for the camera: 12 characters from the pairing alphabet (§6.2), shown once
as `XXXX-XXXX-XXXX`, then only replaceable or removable. The hub sends the camera only an
Argon2id verifier (`local_access`, §6.5), deliberately not anything derived from the
account password, so a stolen camera allows no offline attack on it. The local login
form takes the code with or without hyphens, in any case. The agent allows 5 failed
attempts per 15 minutes in total and then refuses until that time has passed. This is
deliberate: someone who can reach the local UI (for example through a public reverse
proxy) can block the offline code for a while. The lockout does not affect login A.

**Session.** Cookie `ash_session` with 32 random bytes, HttpOnly, SameSite=Lax, Max-Age 30
days, `Secure` when the request came over HTTPS (also `X-Forwarded-Proto: https` from a
connection from 127.0.0.1 or ::1, as for `<base>`). The agent stores only a hash of it,
with the way of login and the time, persistently in its data directory (mode 0600), so
sessions survive restarts and updates. Logging out deletes it.

**Unpairing** (security review, Benjamin 2026-11-04). When the hub says the device is no
longer paired (close code 4403, `paired: false` or a token refused with 403, also after the
account was deleted), the agent deletes the hub keys and the sessions opened through the
hub (login A). It keeps the offline verifier and the sessions opened with the code: while
it has a verifier the local UI stays locked as if paired, so unpairing on the hub does not
open the camera to the whole network. In that state `GET /api/setup` shows the new
`pairing_code` (and `expires_in`) only with a session or in the setup network (§7.1),
else `null`, so nobody else in the network can pair the camera to their account; the login
page hides login A and says the camera is unpaired. Without a verifier the camera is open
as before. The lock ends with the next pairing that follows a pairing code from the hub
(possibly another owner's): then the agent deletes the old verifier and all sessions. A
pairing that comes back without a new pairing code (a token refused once) is the same and
keeps them. Without the code only a reset helps: writing the SD card again (or deleting
`local_auth.json` in the data directory).

**Public page.** The local UI manages the public page (§6.8) through the agent, which
forwards to `GET` and `PUT /device/v1/public`. Writing needs a session. While the hub is
unreachable the local UI shows the last known state read-only, with the note "Hub nicht
erreichbar". On 422 it shows the hub's `detail`.

### 7.5 ASCOM Alpaca (observatory software)

So that N.I.N.A., SGP, Voyager and other ASCOM clients can use the camera as a safety
monitor and sky sensor without a plugin, the agent can run an
[ASCOM Alpaca](https://ascom-standards.org/api/) server. It is off by default and switched
with the settings `alpaca_enabled` and `alpaca_port` (default 11111, §6.9). It only
reports and changes nothing on the camera, so it needs no local login (§7.4). Like
Alpaca in general it has no authentication, so it is meant for the local network only.
It never runs in setup mode (§7.1).

**Discovery.** The agent answers the Alpaca discovery broadcast on UDP port 32227: a
datagram that starts with `alpacadiscovery1` gets the reply `{"AlpacaPort": <port>}`,
sent unicast to the sender's address and port (IPv4 broadcast; IPv6 multicast
`ff12::a1:9aca` if the system has IPv6). If `alpaca_port` or UDP 32227 is already taken
(for example by ASCOM Remote), the server does not start; `status` reports
`alpaca_error` (`port_in_use`) and the local UI shows it.

**Management API** (`/management/apiversions` → `[1]`, `/management/v1/description`,
`/management/v1/configureddevices`) lists two devices with stable `UniqueID`s derived
from the device id: `SafetyMonitor` 0 and `ObservingConditions` 0, both named
"allskyhub <first four characters of the device id in upper case>".

**Device API** `/api/v1/{safetymonitor|observingconditions}/0/{member}` as specified by
ASCOM (Platform 7, `InterfaceVersion` 3 for SafetyMonitor, 2 for ObservingConditions):
`GET` with query parameters, `PUT` form-encoded, parameter names case-insensitive, every
answer `{Value, ClientTransactionID, ServerTransactionID, ErrorNumber, ErrorMessage}`.
`ClientID` and `ClientTransactionID` may come in the query or the form body;
Query parameter names of a GET are case insensitive, those of a PUT body are not (`AveragePeriod`, `Connected`, `ClientTransactionID` exactly); a PUT without its parameter is answered with HTTP 400. The server keeps connections open (HTTP/1.1). `ClientTransactionID` is returned unchanged (0 if missing or not an unsigned 32-bit
number), `ServerTransactionID` counts up per process (unsigned 32-bit, wrapping).
`connected`, `connect`, `disconnect`, `connecting`, `description`, `driverinfo`,
`driverversion`, `interfaceversion`, `name`, `supportedactions` (empty) and
`devicestate` work for both. `devicestate` lists `[{Name, Value}]` with `IsSafe` for the
SafetyMonitor and `CloudCover` and `SkyQuality` (only those with a value) for
ObservingConditions, plus `TimeStamp`; `TimeSinceLastUpdate` is not an operational
property and stays out (ConformU 4.5.0, 2026-10-13). `action`, `commandblind`, `commandbool`
and `commandstring` and the interface members named below as not implemented answer
`0x400` (not implemented). A path that is not a member of the interface, or not all
lowercase (`/api/v1/SAFETYMONITOR/0/…`), is answered with HTTP 400 and a plain-text body, as
Alpaca specifies. Reading a property other than
`connected`, `connecting` and the descriptive ones while not connected answers `0x407`
(not connected).

**SafetyMonitor `issafe`.** True only while all of these hold:

- The newest frame is at most 10 minutes old and its `status.sky` has a `cloud_cover`, that is,
  it is night (sun ≤ −12°, §6.3). In the day and in twilight the monitor says unsafe.
  This is what observatory software expects: flats and twilight work run without a safety
  condition, and only the night's imaging waits for "safe".
- `cloud_cover` is below `safe_cloud_max` (setting, default 30 %). To turn unsafe it has
  to be at or above that on two frames in a row; to turn safe again it has to be at least
  10 percentage points below for `safe_hold_min` minutes (setting, default 10).
- No `lightning` event in the last 30 minutes (§6.4), and no rain: the rain sensor (§7.13)
  is not wet and has not been wet in the last 30 minutes.

Stale or missing data is unsafe; `issafe` never fails with an error once connected.

**ObservingConditions.** `cloudcover` in percent (0..100) and `skyquality` in mag/arcsec²
from `status.sky` (§6.3); `skybrightness`, `starfwhm` and the weather members
(`dewpoint`, `humidity`, `pressure`, `rainrate`, `skytemperature`, `temperature`,
`winddirection`, `windgust`, `windspeed`) answer `0x400`. While a value is not
available (day, twilight, no frame yet) the member answers `0x402` (value not set)
rather than an invented number; ConformU must accept this, otherwise the implementation
follows what ConformU expects and this section is corrected. `timesincelastupdate` gives the age of the newest
measured frame in seconds (`-1` if none), also with an empty or matching
`sensorname`; `sensordescription` names the measurement ("Sternzählung der
Allsky-Kamera", "Himmelshintergrund, normiert"). `averageperiod` reads 0 and accepts
only 0 (other values `0x401`); `refresh` does nothing.

Implementations are checked with ASCOM ConformU.

**Relaying N.I.N.A.** With the settings `nina_url` (for example
`http://192.168.1.30:1888`, empty = off) the agent reads the
state of N.I.N.A.'s Advanced API plugin every 30 s on the local network and reports it as
`status.observatory` (§6.3). It only reads; it never controls N.I.N.A. The Advanced API has no
authentication, so there is no key setting (Benjamin, 2026-10-13). Target names and
sequences can be private: the hub shows `observatory` to the owner and the camera's
members, and on the public page only with the section `observatory` (§6.8, default
false).

**Telescope on the live image.** Roadmap R5 (Benjamin, 2026-12-04). The agent reports where
the telescope points as `status.observatory.mount` (§6.3): from N.I.N.A.'s mount
(`/equipment/mount/info`, read with the rest every 30 s), or, with the setting
`telescope_alpaca_url` (for example `http://192.168.1.30:11111`, which means telescope 0,
or a full `…/api/v1/telescope/<n>` device URL; empty = off), from an Alpaca Telescope:
`connected`, `atpark`, `rightascension`, `declination` every 30 s. The Alpaca telescope
wins over N.I.N.A. Both only read; the agent never moves the mount. `nina_url` and
`telescope_alpaca_url` are changed by the owner only, never by a shared admin (roadmap
C10). The hub turns the position into altitude and azimuth at the image's time and draws a
crosshair with the target's name (or "Teleskop" / "Telescope") onto the live image with the
lens of §4.8, when the position is at most 10 minutes older or newer than the image, above
the horizon and inside the frame. The crosshair is for the owner and the camera's members
only (camera page, and the app's sky overlay), never on public pages.

### 7.6 HTTPS

Roadmap L24, setting `https` (default off). When on, the local UI is also served over
HTTPS on port 8443 with a certificate the agent makes on first use (ECDSA P-256,
self-signed, valid 10 years, subject alternative names: the host name, `<host>.local` and
the current IP addresses; renewed when an address changes), kept in `<data>/tls/` (key
mode 0600). The owner can upload an own certificate and key (PEM) in the local UI
instead; a certificate that does not match its key or has expired is refused. Plain HTTP
on 8080 then answers every page with a redirect to HTTPS, except `/api/setup` and
`/api/health`, which the app's onboarding (§7), the updater (§8) and the watchdog (§8.1)
use, everything in setup mode (§7.1, the setup network), and a reverse proxy on the same
machine (a request from 127.0.0.1 or ::1 with `X-Forwarded-Proto`), which does its own
TLS. `GET /api/tls` shows whether HTTPS is on, whose certificate is used, until when and
its SHA-256 fingerprint; `POST /api/tls` `{cert, key}` installs the owner's pair (400
with `bad_certificate`, `bad_key`, `key_mismatch`, `expired` or `too_large`),
`POST /api/tls/remove` goes back to the camera's own; both restart the agent. An own
certificate that has expired is no longer used. Browsers warn about a self-signed certificate once; the session cookie is `Secure`
over HTTPS (§7.4).

### 7.7 MQTT

Roadmap L23, for home automation (Home Assistant and others). Settings: `mqtt_host`
(empty = off), `mqtt_port` (default 1883), `mqtt_tls` (default off), `mqtt_user`,
`mqtt_password` (`write_only`, §6.9) and `mqtt_prefix` (default `allskyhub`). The agent
connects to the broker on the local network and publishes, with `<base>` =
`<prefix>/<device id>`:

- `<base>/availability`: `online`, retained; the broker's last will sets `offline`.
- `<base>/state`, retained, at most once a minute and after every mode change: JSON
  `{at, mode, exposure_us, gain, mean, sensor_temp_c, cpu_temp_c, cloud_cover, sqm_mag,
  stars, safe}` with the meanings of §6.3 (`cloud_cover` in percent, `safe` the
  safety monitor's verdict of §7.5 or null while it is off).
- `<base>/event`, not retained: every detection (§6.4) as `{kind, at, night_id, ...}`
  without images.
- Home Assistant discovery: one retained config per value under
  `homeassistant/sensor/<device id>/<key>/config` (and `binary_sensor` for `safe`),
  with the device's name and id, so the camera appears as one device.

The agent only publishes; it subscribes to nothing and cannot be controlled over MQTT.
Changing `mqtt_host` or `mqtt_port` deletes the stored password unless the same change
sets a new one, so nobody (a hub included) can send the password to another broker.
A broker that cannot be reached is retried with backoff and never slows capture.

### 7.8 Aircraft (ADS-B)

Roadmap H3 (Benjamin, 2026-10-13): aircraft are labelled over the live image, and meteor
detections that are an aircraft are marked. Two sources:

- **adsb.lol** (hub, always): adsb.lol (ODbL, optional key) gives only current positions,
  so the hub fetches the aircraft within 150 km of a camera every 10 s while that camera
  is online and has a location, and either it is night there (sun below −6°) with meteor
  detection not off, or someone watches its live image; cameras within 150 km of each
  other share one request. adsb.lol counts requests per day (2026: 500 per address
  without a key, 1000 with an adhoc key, 7200 with a feeder key; the window ends at
  00:00 UTC) and reports it in `x-ratelimit-remaining` and `x-ratelimit-reset`. The hub
  sends its key, if set (`x-api-key`), and spreads what is left evenly until the window
  ends: a request at most every 10 s, else every (time left ÷ requests left); while a
  live image is watched a quarter of that, as long as more than 50 are left (Benjamin,
  2026-11-22: 500 a day were spent in the first 80 minutes of the night). If adsb.lol
  answers 429 with the day's share spent, the hub waits until the window ends; on any
  other 429 or a server error (5xx) it waits twice as long before the next request
  (20 s, 40 s, … at most 5 minutes) and goes back to the normal pace after the first
  answer that works (Benjamin, 2026-10-18); positions missing in that time leave meteors
  unchecked and passes by day unrecorded. The credit "Aircraft data: adsb.lol (ODbL)" is
  shown wherever aircraft are drawn.
- **the owner's receiver** (agent, optional): setting `adsb_url`, empty = off, the URL of a
  readsb, dump1090-fa or tar1090 `aircraft.json` on the local network (for example
  `http://192.168.1.40/tar1090/data/aircraft.json`). The agent reads it every 5 s, keeps
  the last 10 minutes of positions in memory, relays them as `aircraft` (§6.3) and uses
  them for its own meteor check below, also while the hub is unreachable. A receiver that
  does not answer is retried and never slows capture; `status.adsb` is `{at, aircraft,
  error}` (when it was last read, how many aircraft, null or `unreachable`/`bad_data`),
  null while `adsb_url` is empty.

The hub merges both per ICAO address: the receiver's position wins while it is at most 30 s
old, else adsb.lol's.

**Matching a meteor.** Only with an orientation (§4.8) and a trusted clock (§4.4). For each
aircraft the position is interpolated over the event's `start − 30 s .. end + 30 s` (ADS-B
latency and exposure), turned into altitude and azimuth from the camera (camera height
taken as sea level, altitude from `alt_m`), giving the aircraft's apparent path. A meteor
is an aircraft when the aircraft is above 5° altitude for part of that window and both ends
of the meteor's track (§6.4 `start_*`/`end_*`) lie within 2° of that path. The nearest such
aircraft is named.

- The agent, with its own receiver, checks every meteor when it saves it: a match fills
  `data.aircraft` and sets an automatic label `false_positive`/`aircraft` (§6.4 Labels),
  which goes to the hub as `event_label`. The event is still saved and sent.
- The hub checks every meteor that has no label set by the owner against the merged positions once
  `end + 60 s` has passed, but only when its kept positions cover the whole window
  `start − 30 s .. end + 30 s`; otherwise (backlog after an outage, a camera offline, an
  imported event, §6.4) the event stays unchecked. A match sets an automatic label the
  same way, which goes to the camera with `label_event`.

Aircraft positions are kept only for this matching (at most 15 minutes on the hub, 10 on
the camera); the label's `detail` is all that stays.

**Live image.** The hub draws each aircraft above 0° altitude onto the newest live frame
with the lens (§4.8, as for constellations) at the frame's capture time, interpolated
between kept positions, or extrapolated from `track_deg` and `speed_kn` for at most 30 s
past the newest one (aircraft without them, or older, are not drawn): a marker, the
call sign and the altitude, with a short trail of its last minute. A switch "Flugzeuge"
next to "Sternbilder" shows them, remembered per browser. Never on the public
page (§6.8).

**By day** (roadmap H9, Benjamin, 2026-10-15). The meteor detector finds overflights only
at night; by day the hub lists the aircraft that crossed a camera's sky from the ADS-B
positions alone, without looking at the images. Hub only: the camera and the protocol do
not change.

- *When.* While the camera is online, has a location and the sun is at −6° or above, the
  hub fetches its area from adsb.lol every 30 s (10 s while someone watches the live
  image, as above). Cameras still share one request per area. The owner switches it off
  per camera on the hub ("Flugzeuge am Tag", default on); off, the hub fetches by day only
  for the live image, as before.
- *A pass.* The positions of one aircraft (ICAO address) while it is at least 20° above
  the horizon seen from the camera (altitude and azimuth as for a meteor match, camera at
  sea level), from the first to the last such position. 20° keeps out aircraft that are
  only dots near the horizon: an airliner at 11 km is then at most about 30 km away. A gap
  of more than 2 minutes without a position ends the pass; a pass shorter
  than 20 s or with fewer than two positions is dropped.
- *What is kept,* per pass: ICAO address, call sign, registration and type code if
  adsb.lol gives them (`r`, `t`), `start` and `end`, the highest altitude above the horizon
  and when it was reached, the azimuth and altitude at both ends, the flight altitude
  (`alt_m`) and the smallest distance to the camera in km. Nothing else of the track is
  kept; the 15-minute limit above still holds for the raw positions.
- *Which day.* A pass belongs to the local date it starts on and is stored under that
  date's evening night id, like the day products (§5.2): it is shown with that day's
  timelapse. Passes are deleted with the night's other data on the hub.
- *Shown* on the hub's "Überflüge" page of that night id, in a section "Am Tag" after the
  night's map and list (Benjamin, 2026-10-19), with a sky map of its own like the night's
  (each pass a line from its start through its highest point to its end, played over the
  day, no constellations; Benjamin, 2026-10-19) and a list: time, call sign (linked to adsb.lol's map of that aircraft at that
  time), type, highest point as compass point and altitude, closest distance, flight
  altitude. If the hub has the camera's frame nearest the highest point in its frame index
  (§5.1), a click shows it, fetched with `upload_frame` when first opened, with the
  pass drawn with the lens (§4.8) as a line from its start through its highest point to
  its end; without an orientation nothing is drawn. The night page counts them ("12 Flugzeuge am Tag"). They are never
  events: no `event` id, no label, not sent to the camera, not in the night summary's
  meteor or overflight counts, and not on the public page (§6.8). The hub's privacy page says that call signs of passes are kept with the night.
- *Credit* "Aircraft data: adsb.lol (ODbL)" under the list, as everywhere aircraft are
  shown.

### 7.9 Satellites

Roadmap H6 (Benjamin, 2026-10-13): the hub names satellites among the meteor events, as it
names aircraft (§7.8); the camera needs no orbital data and no new dependency.

The hub loads the orbital elements (GP data) of CelesTrak's groups `active` and `visual`
once a day. For every meteor event that has both track ends (§6.4; they need an orientation
and a trusted clock), no label set by the owner and is not imported, it propagates every
satellite (SGP4) over `start .. end` in steps of at most 1 s, and keeps those above 5° and
in sunlight (the earth's shadow as a cylinder) for part of that time. A satellite is the
streak when both track ends lie within 1° of its apparent path and the streak is not longer
than that path plus 2°. If an aircraft (§7.8) and a satellite both match, the nearer one
counts. A match sets the automatic label `false_positive`/`satellite` with `detail` the
satellite's name and NORAD number (`"STARLINK-1234 44238"`; the ISS and Tiangong as
`"ISS"` and `"Tiangong"`), which goes to the camera with `label_event`. Events are checked
when they arrive, also after an outage, since orbits can be computed for any time.

### 7.10 Lightning cross-check

Roadmap H8 (Benjamin, 2026-10-15): the camera sees a flash only as sky that lights up for
one frame, which a lamp or a car near the camera does as well; its storms on calm October
nights were such light. The hub therefore checks lightning against the flashes the
Lightning Imager on Meteosat Third Generation (MTG-I, EUMETSAT open data, a free account)
saw from space.

The hub loads LI's flash product (LI-2-LFL) every 10 minutes for Europe and keeps 48 hours
of flashes (time, latitude, longitude). A lightning event is near a storm when LI saw a
flash within 400 km of the camera in `start − 60 s .. end + 60 s`; farther, its light is
below the horizon. When the event has an `azimuth_deg` (§6.4), the flash must also lie in
its direction: its compass bearing from the camera within 60° of `azimuth_deg`; light from
the north is no flash of a storm in the south (Benjamin, 2026-10-15: a lamp's glow from the
NNW was "confirmed" by storms elsewhere within 400 km). Without `azimuth_deg` any direction
counts. The hub keeps, per event, the nearest flash that counts and shows it next to the
event ("Blitzsatellit: Blitze in 230 km Richtung NW"). When LI saw no flash that counts
for any checked event of a storm (every event with the same `data.storm`, §6.4), each of its
checked events gets the automatic label `false_positive`/`other` with detail
`kein Gewitter (Blitzsatellit)`, which goes to the camera with `label_event`; one confirmed
event keeps the whole storm unlabelled. Not checked, shown as unchecked and never labelled:
imported events, events older than the kept flashes and events whose window LI data does not
cover (an outage on either side). Gaps in LI data no longer hold back the label of a storm's
other events (Benjamin, 2026-10-15: 85 of 90 flashes of a lamp's "storm" had no flash in
their direction, 5 fell into gaps, and the storm stayed unlabelled). Labels set by the
owner win as always (§6.4 Labels).

### 7.11 Weather sensor and dew heater

Roadmap L30 (Benjamin, 2026-10-15): housings such as Daniel Nimmervoll's bring a dome
heater (resistors switched by a MOSFET on a GPIO pin) and room for a BME280. The agent
reads the sensor and keeps the dome free of dew.

**Sensor.** Setting `env_sensor`: `off` (default) or `bme280` (I²C bus 1, `env_sensor_address`
`0x76` default or `0x77`). The agent reads temperature, humidity and pressure every 30 s
and computes the dew point (Magnus formula). `status.env` is `{at, temperature_c,
humidity_pct, pressure_hpa, dewpoint_c, error}` (`error` null, `not_found` or `bad_data`),
null while `env_sensor` is off. A sensor that fails is retried every minute and never slows
capture. The values go to the hub with `status` and from there to the charts
(temperature, humidity and dew point over the night), to MQTT (§7.7) and to Alpaca
ObservingConditions (§7.5: `temperature`, `humidity`, `dewpoint`, `pressure` then answer
instead of `0x400`). Overlay fields (§7 Overlay) `env_temp`, `humidity`, `dewpoint` and
`heater`.

**Heater.** Settings `heater`: `off` (default), `auto` or `on`; `heater_gpio` (BCM pin
number, no default: the owner names the pin, nothing is switched before); `heater_active_low`
(default false; true for a stage that switches on with a low level). In `auto` the heater is
on when the temperature is within `heater_dew_margin_c` (default 3 °C) of the dew point or
the humidity is at least 90 %, and off again once it is more than 1.5 °C above that margin
and below 85 % (hysteresis). Without a working sensor `auto` heats whenever the camera is in
night mode. The heater is always off above 45 °C measured temperature, switches at most
once a minute, is off while the agent stops (the pin is set to off and released), and
`status.heater` is `{on, reason}` with `reason` one of `off`, `on`, `dew`, `humidity`,
`night`, `too_warm`, `rain` (the rain sensor is wet, §7.13: `auto` dries the dome). The owner wires the stage so that a released (floating) pin means off.

The image enables I²C (`dtparam=i2c_arm=on`) and puts the agent's user in the groups `i2c`
and `gpio`; the agent uses `smbus2` and `gpiod` (libgpiod), which work on the Pi 4 and
the Pi 5.

### 7.12 Lightning sensor

Roadmap L31 (Benjamin, 2026-10-15): an AS3935 lightning sensor hears strikes by their
radio crackle up to about 40 km, by day and night, and confirms the camera's flashes on the
spot, also without the hub (§7.10).

Settings `lightning_sensor`: `off` (default) or `as3935` (I²C bus 1, `lightning_sensor_address`
default `0x03`, interrupt on `lightning_sensor_irq_gpio`, BCM pin, no default), and
`lightning_sensor_indoor` (default false: the sensor's outdoor gain; true inside a
housing that dampens). The agent calibrates the sensor's antenna once at start, reads a
strike on its interrupt (estimated distance 1..40 km or "out of range", energy) and counts
disturbers and noise; it never slows capture. `status.lightning_sensor` is `{at, strikes_30min,
nearest_km, last_strike_at, error}` (`error` null, `not_found`, `no_interrupt` when the
interrupt line stays silent while the antenna is tuned, or `bad_data`), null while off.

- **Confirmation.** While the sensor is on, every `lightning` event (§6.4) gets
  `data.sensor_km`: the nearest strike the sensor heard in `start − 60 s .. end + 60 s`,
  or null if it heard none. A storm (all events with the same `data.storm`) in which the
  sensor heard no strike at all gets the automatic label `false_positive`/`other` with
  detail `kein Blitz am Sensor` (§6.4 Labels), sent as `event_label`; the hub's
  satellite check (§7.10) then labels nothing more, labels set by the owner win as always.
- **Without a flash.** Strikes the sensor hears by day or behind clouds are no events;
  they are counted in `status.lightning_sensor` and make Alpaca's SafetyMonitor (§7.5)
  unsafe for 30 minutes after the last one, as a `lightning` event does.
- MQTT (§7.7) publishes `strikes_30min` and `nearest_km`.

### 7.13 Rain sensor

Roadmap R1 (Benjamin, 2026-12-04, from the research pass: AllskyTeam's
`allsky_raindetector`, indi-allsky #2800, Zenivo). A cheap rain board (FC-37, YL-83 and the
like) has a comparator with a digital output that changes level while drops bridge its
comb. The board's VCC goes to 3.3 V (pin 1 or 17), never to 5 V: its output then carries
5 V and damages the GPIO. The settings help says so.

**Sensor.** Setting `rain_sensor`: `off` (default) or `gpio`, the board's digital output on
`rain_gpio` (BCM pin number, no default; never the heater's or the lightning sensor's pin,
the settings refuse it and the agent leaves the sensor off) with `rain_active_low` (default
true: most boards pull the output low when wet). The agent reads it every 10 s with the
pin's pull-up: wet after 3 wet readings in a row, dry again only after 10 minutes of dry
readings without a break. `status.rain` is `{at, wet, since, error}` (`at` the last
reading, `since` when it turned wet or dry, `error` null or `not_found` when the pin cannot
be opened, retried every minute), null while `rain_sensor` is off. The camera check (§7)
reports it as `rain_sensor`.

**Effects.** While wet and for 30 minutes after it turned dry the Alpaca SafetyMonitor is
unsafe (§7.5). The heater in `auto` is on while wet, `reason` `rain` (§7.11), within its
limits (always off above 45 °C, at most one switch a minute). MQTT publishes `rain_wet` in
the state and a binary sensor "Regen auf der Kuppel" (§7.7). ObservingConditions
`rainrate` stays `0x400`: the board measures no amount.

**Hub.** The camera page shows "Regen auf der Kuppel" / "Rain on the dome" while wet. When
`status.rain.wet` turns true, owners with the account setting `notify_rain` (default off)
hear of it, at most once every 6 hours per camera: by e-mail with `notify_by_mail`, by push
once push is on.

Recognising drops on the dome in the image itself follows once there are frames of a wet
dome to tune it on; until then only the sensor counts.

### 7.14 Aurora cross-check (proposal, 2026-12-30)

The camera recognises aurora by its colour alone (§6.4 `aurora`): green, structured, low in
the sky. Cloud lit from below, moonlit cloud and a white balance that is off can look the
same; the reference camera reported seven "auroras" in two nights with a Kp between 2 and
4.3. Without a geomagnetic storm there is no aurora at mid latitudes, so the hub compares
every `aurora` event with NOAA's planetary Kp index (public domain; the list the aurora box
on public pages already uses, about a week back and three days ahead, three hours a value).

An aurora is possible when the highest Kp from three hours before the event to three hours
after it reaches `(65 − |geomagnetic latitude|) / 2.2 − 2`: the rule of the public page for
the eye, less 2, because a camera sees aurora fainter and lower. The latitude is that of the
centred dipole, not the geographic one. If it is not possible, the event gets the automatic
label `false_positive`/`other` with detail `zu ruhiges Erdmagnetfeld (Kp)` (§6.4 Labels),
which goes to the camera with `label_event`: it then counts nowhere (summary, pushes, public
page, statistics) and stays in the list of dismissed events. The hub checks an event when it
arrives, before anyone is told of it, and all events of the last six days every 10 minutes
(the values are at most 15 minutes old), as NOAA's values are estimates at first; when they
rise enough the label is taken off again and the event is told like a new one (push, Discord,
cameras around it), unless it is too old for that by then.
Labels set by the owner win as always.

Not checked and never labelled: imported events, cameras without a place, and events the
values do not cover (NOAA unreachable). The detector itself is unchanged.

## 8. Updates

Signed update packages (agent and profiles), installed by the device itself into an
A/B slot; the previous version is restored automatically if the new one does not
report healthy within a timeout.

- **Channel:** a JSON manifest `{channel, version, released_at, bundle: {url, sha256,
  size}}` (`allskyhub_protocol.updates`) at a fixed URL, with a detached Ed25519
  signature over its bytes at the same URL + `.sig`. The camera trusts the release keys
  in `/etc/allskyhub-agent/update-keys/`, which only an image brings, as changed by the key
  list.
- **Key revocation:** `keys.json` next to the manifest (+ `.sig`), signed by an emergency
  key from `update-keys/emergency/` (these sign nothing else): `{serial, issued_at,
  revoked, added}` (`allskyhub_protocol.updates.KeyList`), `revoked` the SHA-256 of each
  revoked release key's DER, `added` new release keys (base64 DER). Each list is complete
  and replaces the one before; the updater fetches it before the manifest and keeps the
  newest in its state folder, taking only a higher `serial`, so an older list, a missing
  one or one signed otherwise changes nothing. Release keys are the image's plus the added,
  minus the revoked. A leaked main key is revoked and replaced without a new image
  (Benjamin, 2026-10-13); a leaked emergency key needs a new image.
- **Bundle:** `<version>/` with the agent's venv, unpacked into
  `/opt/allskyhub-agent/releases/`; `current` points to the running one and is
  switched with one rename.
- **Updater:** a root systemd timer (10 min after boot, then hourly). Only newer
  versions, only with a valid signature and checksum, only while the agent reports day
  mode. Healthy means the local `/api/health` (§7; open without a login, only `version`,
  `frames` and the newest frame's `mode` and `captured_at`) reports the new `version`, and
  `frames` > 0 if the old one captured, within 5 min; else it switches back and skips
  that version. A power cut between switch and check is finished on the next run.
  Before switching, the updater starts the unpacked release once
  (`.venv/bin/allskyhub-agent --version`): a bundle is bound to the Python of the system it
  was built for, so on another one (a camera not made from the image) it cannot start.
  Then the running agent is left alone, the state is `failed` with the code
  `incompatible`, and that version is skipped like one rolled back. The files of a
  release that was rolled back or did not start are removed.
- **Asked for in the local UI** (roadmap L14) or, for `now`, by the hub's `update` command
  (§6.5): the agent writes `now` or `rollback` into
  `/var/lib/allskyhub-agent/update-request`; `allskyhub-updater.path` starts the updater,
  which reads and deletes it. `now` checks at once and installs also at night;
  `rollback` switches to the previous installed release with the same health check and
  marks the current one as not to be installed again by itself.
- **What's new:** each bundle brings `allskyhub_agent/update/news.json`, newest first, per
  version a few short points for owners in German and English (`de`, `en`, at most 8,
  each ≤ 300 characters). The local UI's update page lists the running release's and the
  ones before (at most 5); after an update the local UI shows the running release's points
  once, until "Verstanden", remembered per browser (a browser seeing the camera for the
  first time only notes the version). The release workflow refuses a tag without an entry
  and takes the release notes from it (Benjamin, 2026-10-20, after Allsky #5426).
- **System steps:** a bundle brings only the agent's venv, so system settings a feature
  needs beyond it are applied by the updater on every run by day (not at night, since
  they can restart the agent), with the code of the running release
  (`allskyhub_agent.update.system`). Each step does nothing when already in place and only
  on an allskyhub camera (the user `allskyhub` exists). A camera flashed before a feature
  gets it one updater run after the update that brings it. Today: the groups `i2c` and
  `gpio` and the agent user in them, a unit drop-in with `SupplementaryGroups=i2c gpio` when
  the unit lacks them (then the agent restarts), `i2c-dev` in `modules-load.d`, and
  `dtparam=i2c_arm=on` appended under `[all]` to `config.txt` unless I²C is already on
  (`/dev/i2c-1` or such a line), which asks for the daytime reboot below through
  `/run/reboot-required` (SPEC §7.11, §7.12).
- **System updates:** Debian and Raspberry Pi OS security updates install by themselves
  (unattended-upgrades, no automatic reboot by apt). When they need a reboot
  (`/run/reboot-required`, a new kernel), the agent reboots once it is day: sun at least
  10° up, local time 10:00 to 16:00, no product being built, no update installing, at
  most once a day (Benjamin, 2026-10-13); until then `status.reboot_required` is true and
  the local UI and the hub show "Neustart für Sicherheitsupdates ausstehend".
- **Firewall:** the image's `nftables.conf` drops incoming connections except replies,
  ICMP, DHCP for the camera itself, the local web UI (8080, 8443), mDNS, SSH (off unless the
  owner turned it on) and, from the setup network `10.42.0.0/24`, DHCP and DNS (§7.1). It
  replaces only its own tables, never NetworkManager's. The agent's polkit right covers only
  what setup mode needs: activating connections, Wi-Fi scan and sharing, and adding
  connections; not the hostname, DNS, radio switches, sleep or checkpoints.
- Details and key handling: `docs/updates.md`.

### 8.1 Watchdog

The camera keeps itself working without anyone at it (roadmap L17). Capture never
depends on the hub (rule 1), so nothing here reacts to the hub being unreachable.

- **Agent:** runs under a systemd watchdog (`WatchdogSec=5min`) and pings it only while
  frames keep coming (a new frame within 10 minutes, or within 20 minutes of starting while
  it looks for the camera). A hung capture is restarted by systemd.
- **Watchdog check:** `allskyhub-watchdog.timer` runs `allskyhub-agent watchdog` as root
  every 5 minutes. It reads `GET /api/health` (§7) and escalates while the frame count does
  not rise: after 20 minutes restart the agent, after 35 minutes (and 15 after that restart)
  reset the ZWO camera on USB (`authorized` 0 → 1) and restart, after 60 minutes reboot, at
  most once every 6 hours. Once frames come again the ladder starts anew. If the local
  network (the default gateway answers a ping, or DNS resolves) has been unreachable for 3
  hours on a camera that had a network before, it reboots, with the same 6-hour limit. It
  does nothing while the updater switches versions (§8). State in
  `/var/lib/allskyhub-watchdog/state.json`.
- **Hardware:** systemd drives the Raspberry Pi's hardware watchdog
  (`RuntimeWatchdogSec=15s`), so a hung system resets itself.

## 9. Milestones

- **M0 – core (this repository's start):** protocol models, agent core (sun, day/night,
  auto exposure, storage), simulated camera, CLI.
- **M1 – real cameras:** ZWO (ASI SDK) and libcamera adapters, profiles, local web UI
  with focus helper.
- **M2 – hub:** pairing, live image, latest image page, device status.
- **M3 – app:** Flutter app (pairing, live view, settings, push), Codemagic builds.
- **M4 – products and detections:** timelapse, keogram, startrails, detection modules.
- **M5 – image and updates:** Pi image build (`docs/image.md`), signed A/B updates.

## 10. Connected cameras (SharedSky, draft)

Benjamin, 2026-11-05: cameras running other software (indi-allsky, Allsky, own code) join
the network for joint measurements, as simply as possible: a free account, "Kamera
verbinden", copy two values. No MQTT, no FTP, no port forwarding: the camera sends over
HTTPS to the hub. This is a separate interface from the device protocol (§6); it is
versioned on its own (`connect/v1`) and changes only additively.

### 10.1 Station

A connected camera is a *station* of its owner's account, shown and paired like an
allskyhub camera (meteor pairs, fireballs, showers, sky brightness, aurora), with the
same privacy: its exact place is used for measurements and shown publicly only rounded
(as in §6.8), and it takes part in matching sightings by eye (fireball reports) only by
the rules for cameras: with a public page or in the network, at a rounded place. Its id
is a device id (ULID, 26 characters, the same namespace). Creating one asks for the
software (indi-allsky, Allsky, other) and the owner's consent to the terms (images stay
theirs; measurements are shared under CC BY 4.0 with the station's name, §10.6). The hub
then shows, once, the station's id and a secret of 64 hex characters; a new secret can
be made at any time and ends the old one. For `connect/v1` the hub keeps only a hash of
the secret (as for local logins, §7.4); an indi-allsky station's secret is kept
encrypted with a key of the hub's vault, because indi-allsky's signature (§10.3) needs it
in clear on the receiving side.

**Clock.** `clock_synced` is the station's own word; the hub also checks it against the
moment a frame arrives. A frame whose `time` lies more than 60 s after its arrival
always counts as a wrong clock. A frame that is too old (more than 120 s plus its
exposure before its arrival) counts only while the station sends live: when its last
three frames came about as fast as they were taken (the gaps between their `time`s and
between their arrivals differ by less than half); a station catching up after an
outage sends faster than it took them, and those frames do not judge its clock. Three
wrong frames in a row make the clock untrusted until 10 judged frames in a row are
right. Only meteors of a station with a trusted clock (both its word and the hub's
check) are paired.

**Limits and keeping.** At most 3000 events a night, as for cameras. Of a station's
frames the hub keeps a thumbnail every 5 minutes (and the latest), for as long as a
camera's (§4.5, the owner's plan), full frames of events like event images, and at most
500 MB per station; above that the oldest full frames go first (Benjamin, 2026-11-05: the
server's disk is shared). When the owner removes a station, its images, its exact place and its
secret are deleted at once; what stays is §10.6.

The hub works out the station's orientation itself (§4.8, the same acceptance) from clear
night frames, at most 3 tries a night and again after 7 days, and asks for a full frame
when it needs one (§10.3, `want_full_frame`). Without an orientation and a trusted clock
(`clock_synced`), a station's meteors are kept but never paired.

### 10.2 Open API (`connect/v1`)

Base `https://<hub>/api/connect/v1`, JSON in UTF-8, times ISO 8601 UTC. Each request
carries `Authorization: Bearer <station id>:<secret>` over HTTPS. Limits per station:
120 requests a minute, frames ≤ 8 MB, a thumbnail ≤ 300 kB. Unknown fields are ignored,
missing optional ones are null.

- `PUT /station` — `{name, latitude, longitude, elevation_m, software, software_version,
  lens: {focal_mm, f_ratio, projection} | null, width, height, clock_synced}`. Sent at
  start and on changes; answers `{orientation: {...} | null, want_full_frame}`.
  `width` × `height` is the full frame as the station saves it (after any crop), the
  image that `POST /frames` sends in full and `POST /events` sends; pixel positions
  (`track`) and the orientation are in that frame. A change of size drops the
  orientation, which the hub then solves anew.
- `POST /frames` — multipart: `metadata` (JSON `{time, exposure_s, gain, night,
  clock_synced, stars | null, sky_brightness | null}`, `time` = mid-exposure) and `image`
  (JPEG). By default a thumbnail (longest side ≤ 640 px); the full frame when the last
  answer had `want_full_frame`. Every frame is looked at, a thumbnail every 5 minutes is
  kept (§10.1); answers `{want_full_frame}`.
- `POST /events` — multipart: `metadata` (JSON `{kind: "meteor", start, end, peak 0..1 |
  null, track: [[x, y], …] (pixels of the full frame, 2–32 points along the streak),
  clock_synced}`) and `image` (the full frame the meteor is on). The hub turns the track
  into directions with the station's orientation and handles it as an event of §6.4;
  answers `{id}`. `peak` is optional: without it the hub measures the track's
  brightness in the image itself, on the same 0..1 scale as §6.4, for the fireball
  threshold.

Errors answer `{error: "<code>"}`: 400 `bad_request` (a field missing or out of range,
with `field`), `bad_image` (not a readable JPEG) or `wrong_size` (not `width` ×
`height` where the full frame is required); 401 `unauthorized` (unknown station or
secret); 413 `too_large`; 429 `too_often` or `night_full` (3000 events), with
`Retry-After`.

### 10.3 indi-allsky without installing anything

indi-allsky's SyncAPI (its upload to a remote indi-allsky server) is understood as is: in
its configuration the owner enables SyncAPI with base URL `https://<hub>/indi-allsky`,
user = station id and API key = secret, and sets images to every frame. The hub accepts
`POST|PUT <base>/sync/v1/camera` (station data: `latitude`, `longitude`, `elevation`,
`lens*`, `width`, `height`, `name`) and `<base>/sync/v1/image` (`createDate` in Unix seconds at the exposure's start, `exposure`,
`gain`, `night`, `sqm`, `stars`, `detections` and the JPEG), authenticated like
indi-allsky does: `Authorization: Bearer <user>:<hmac>` with
HMAC-SHA3-512(secret, decimal floor(unix time / 300) ‖ metadata JSON bytes), checked
against the windows n, n − 1, n + 1, n − 2, n − 3 and n − 4 (n the current one; long
uploads take time), as indi-allsky's own server does. Other SyncAPI paths answer 200 and are dropped.
The hub keeps a thumbnail of each image and the full frame only for images with
`detections` > 0 and when it asked for one; it runs its own meteor detection on those.
Such an image is kept as a meteor event with `candidate: true` in its data. A candidate
counts nowhere and sends no push, like a dismissed event (§6.4), until the hub's own
detection finds a meteor on that frame (which replaces it) or the owner confirms it:
indi-allsky counts lines of any kind, and a dusty dome gave over 100 "meteors" an hour
(Benjamin, 2026-12-13).

### 10.4 Allsky

A module `allsky_sharedsky` for the Allsky module system sends `PUT /station` and, after
each image, `POST /frames` and, when the meteor detection of the AllskyTeam's module
repository (`allsky_meteordetect`, "Meteor Detection (temporal)", which sets
`AS_METEORCOUNT` and the meteor image's path) confirmed one, `POST /events`. It is in the
AllskyTeam's module repository (installed with Allsky's Module Manager); its source stays
in this repository. "Kamera verbinden" offers Allsky as its own software, which leads to
the module; an Allsky camera without it can still join by its image address (§10.7).

### 10.5 Developer documentation

The hub serves the open API's documentation at `/entwickler/connect` (German and English),
with an example in Python and in curl, and a test mode: a station can send to
`/api/connect/v1/test/…`, which checks every field and answers what it understood, stores
nothing and counts no limits beyond the 120 a minute.

### 10.6 Terms and credit

A station's images are its owner's: the hub shows them only where the owner allowed and
always with the station's name. Its measurements (times, tracks, trajectories, rates,
sky brightness) are shared under CC BY 4.0 with the station's name as credit, which is
what lets the hub pass them to partners. Every result page names the stations behind it.
The owner can leave at any time; their measurements already in joint results stay, under
their name or, if they ask, as "eine Station im Netz".

**Visibility** (Benjamin, 2026-11-07). The owner chooses, when connecting and at any time
after, whether the station is named (otherwise "eine Station im Netz"), is on the network's
map (its place rounded to 0.1°), has a public page (`/sky/<slug>` as in §6.8) and shows
its images there; all but the images are on by default. Stations that joined before these
choices existed get the same defaults a week after a mail to their owner, unless the
owner chose otherwise.

### 10.7 Stations by their image address

Benjamin, 2026-11-05: most cameras publish their latest image at a fixed address (an
Allsky or indi-allsky website, AllSkyKamera, own builds); such a camera joins without
changing anything on it. Nothing is shown in its image for this: an admin checks every
such station by hand before the hub fetches anything.

**Asking.** The owner creates a station with the software "Bild-Adresse" and gives the
image's address (`https://` or `http://`, no credentials in it), the camera's place (map
pin or latitude, longitude, elevation), optionally the lens, and how the admin can tell
the camera is theirs: a screenshot of the camera's own settings page that shows the
address, a photo of the camera at that place, a link to their own website with the
image, or a sentence. They consent to the terms (§10.6) and to the hub fetching that
address (its traffic is theirs, §10.7 Fetching). The station waits as `pending`.

**Checking.** The admin page lists pending stations with the owner's address and proof
and, fetched once when the admin opens it, the image at the address beside a map of the
given place. The admin approves or declines with a short reason; the owner gets a mail
either way. Until approved the hub fetches nothing else. A station whose image no longer
fits its place and orientation (§4.8 fails 3 nights in a row on clear frames) goes back
to `pending`. Anyone may ask an admin to remove a station that shows their camera
(contact on /mitmachen); the admin pauses it at once and asks its owner.

**Fetching.** With `If-None-Match`/`If-Modified-Since`, as
`User-Agent: SharedSky (+https://allskyhub.org/mitmachen)`, every 30 s at first; then the
hub follows how often the image actually changes (half its usual change interval, at
least 30 s, at most 5 min). Only ports 80 and 443. The name is resolved at each fetch,
only public addresses count (never loopback, private, link-local, multicast or the
hub's own), and the hub connects to exactly the address it checked (pinned; TLS name
and `Host` stay the name), so a second lookup cannot lead elsewhere; each of at most 3
redirects is checked and pinned the same way. Only `image/jpeg` (at most 8 MB, 50 MP) or
`image/png` (at most 8 MB, 16 MP), 15 s timeout for each step and 60 s for a whole fetch
with its redirects. The hub asks for the image unpacked (`Accept-Encoding: identity`); an
answer with another `Content-Encoding` is an error, as a few bytes could unpack to
gigabytes (Benjamin, 2026-12-26). An unchanged image (same ETag, date
or bytes) is not processed again. Errors back off (1 min doubling to 1 h); after 24 h of
errors the station pauses and its owner gets a mail. A 429 or 503 is honoured with its
`Retry-After`.

**Time.** From the image's EXIF `DateTimeOriginal` with `OffsetTimeOriginal` when it has
one, else from the camera's time zone at its place, else the response's `Last-Modified`,
else the moment of the fetch; the source is kept with the frame. The clock check of
§10.1 judges these times like a station's own; a station whose times come only from
the fetch is never trusted for pairing (its meteors still count for showers and the
night).

**Processing.** Each new image is a frame of §10.2: a thumbnail is kept by §10.1 and the
hub solves the orientation from it (§10.1). Sky brightness, clouds and aurora come from
the same frames as for cameras. Meteors need more, as the camera's detection compares a
frame with the one before and after:

- Published images carry overlays (time, exposure, temperature) that change in every
  frame and are often scaled down. The hub builds a mask per station from the pixels
  that change in nearly every frame, adds the horizon from the orientation, and keeps it
  current.
- It looks for meteors only in runs of at least 3 frames of the same size that came at
  most twice the usual interval apart, and only in frames at least 1280 px wide;
  smaller images serve brightness, clouds and aurora only.
- It uses the camera's detection without its several-frame logic and aircraft check,
  so such a meteor carries `source: "image_url"` in its data, and until a trial has
  shown its quality (as in N1c) it counts for showers and the night but is not paired.
  A meteor keeps its full frame and is an event like one from `POST /events`.

### 10.8 Fireballs sent later

Benjamin, 2026-11-08. The owner of a station or camera may send a fireball recorded before,
up to 12 months back, on the web page `/nachreichen/<id>` or in the app (the same steps
through `/api/v1/devices/<id>/late`): its full frame (JPEG or PNG,
≤ 8 MB, in the size of the camera's orientation, §4.8), the mid-exposure time as local
time with a time zone, the exposure (≤ 120 s) and then its track as 2–32 pixel points
along the streak; the size may also be one of an orientation the camera had before (below).
A camera without an orientation cannot send any yet. At most 20 uploads
and 60 checks a day per owner, deleted ones included.

The hub checks it in the background. The sun must have been at −18° or lower at the
given time and place. The frame is solved (§4.8, the same acceptance, without a second
frame; the track is painted over in the sky's median first, so the fireball's fragments
are not taken for stars) at that time and the camera's place, and accepted only when it
is mirrored like the camera's orientation and both solutions put every pixel of the sky
from 30° altitude up within 0.5° of each other. A wrong time turns the sky rigidly about
the pole, which the fit takes as another lie of the camera; compared as directions this is
about 15° an hour at any latitude, so 0.5° is the same camera at the same place with the
sidereal time right to about 2 minutes. The stars cannot tell the date (a day later and
3 min 56 s earlier fits as well): date and seconds are the owner's word, unless the moon
says otherwise. When the moon stood at least 10° high and at least a tenth lit at the given
time, the hub looks at the frame's saturated patches (the track painted over; none within 5°
of the track, the fireball's own glow, nor at the frame's edge, where overlay text is): one
that reaches within 3° of where the frame's own solution puts the moon confirms the date;
without one, a compact patch at least 2° across above 20° altitude elsewhere (the moon of
another day) fails the check (`moon`). Anything else says nothing, a missing moon too
(clouds, or a camera that shortens its exposure for the moon).

When a camera is moved, its orientation before is kept (Benjamin, 2026-11-08): whenever a
new orientation (§6.3 from the camera, §4.8 from the hub for a station) puts the sky more
than 1° from the one before as above, is mirrored otherwise or has another size, and when
a new frame size drops it (§10.2), the one before is stored with the time it was replaced,
unless it is within 1° of the one stored last, which then holds until now; at most 20 a
camera, none older than 12 months. An orientation held from the time the one before it was
replaced until its own; an upload is compared with those of its size that held at the
given time, 2 days either side (a solve trails a move), and passes when one fits. Last, the hub's
own measure of the track (§10.2 `peak`, and its ends' directions from the frame's own
solution) must give a fireball: `peak` ≥ 0.9 or a track of at least 15°.

An accepted fireball becomes a `meteor` event with `imported: true` (§6.4) at the given
time (`start`, `end` from the exposure), with its pictures; it is never a push or an alarm,
and is paired by the rules of §6.4 and §10.1 with the owner's time taken as trusted. Its
pairs are marked as sent later wherever they are shown. A camera that already has a
meteor in that window refuses it. One that fails stays visible to its owner only, may be
checked again with another time, and goes after 30 days. The owner can delete one at any
time, and with it every pair it made; an admin can hide an accepted one, which then counts
nowhere and loses its pairs.


### 10.9 Zenivo without installing anything

Benjamin, 2026-11-15. Zenivo's sync (its `--sync-target`, a push to a remote ingestion
server) is understood as is. The owner creates a station with the software "Zenivo"
(place, elevation, time zone and optionally the lens as in §10.7) and starts Zenivo with
`--sync-target https://<hub>/zenivo/<station id>.<secret>`; Zenivo appends
`/api/allsky/ingest/<kind>` itself. The secret is in the path because Zenivo's running
client sends no token; the hub and its web server log this path without it.
`X-Device-Id` (it carries the camera computer's host name) is neither stored nor shown.

- `POST <base>/api/allsky/ingest/frame` — multipart `image` (JPEG, ≤ 8 MB), headers
  `X-Exposure-Sec`, `X-Gain-Db`. A frame of §10.2.
- `POST <base>/api/allsky/ingest/telemetry` — JSON; read: `capture_time` (ISO 8601 with
  offset, the end of the capture), `star_count`. It belongs to the frame received just
  before it (at most 30 s earlier); that frame's time is `capture_time` minus half the
  exposure. A frame without telemetry has the time of its arrival minus half the
  exposure, and such a station is never trusted for pairing.
- `POST <base>/api/allsky/ingest/event` and `…/summary` answer 200 and are dropped.
  Other paths answer 404.

Answers are `{"ok": true}`; errors as §10.2 (401 for an unknown station or secret, or one
that is not a Zenivo station). Limits as §10.2. The frames carry Zenivo's text stamp and
come once a minute with gaps between exposures: they are processed as images of §10.7
(overlay mask, meteors only in runs of at least 3 frames at least 1280 px wide, source
`zenivo`, counted for showers and the night but not paired until a trial has shown their
quality). No admin check as in §10.7: the camera itself sends, with its secret.
