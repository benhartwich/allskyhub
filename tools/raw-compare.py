"""Compares the agent's own 8-bit picture from RAW16 with the ZWO SDK's RGB24 (SPEC §4.15).

The section asks for this on the reference camera before a release takes night frames raw:
the frame means must agree within 2 % per channel, and the plate solve and the star count
must not get worse. Run it at night, with the agent stopped (the camera is exclusive)::

    sudo systemctl stop allskyhub-agent
    uv run python tools/raw-compare.py --asi-sdk /path/libASICamera2.so \\
        --exposure-s 30 --gain 250 --lat 50.04 --lon 10.39 --out /tmp/raw-compare
    sudo systemctl start allskyhub-agent

It takes the SDK's picture and the raw one in turn (`--pairs`, ending with the SDK's: the
sky drifts, and a star count is only worth something against its neighbours), then
two short raw frames with a different red white balance to see whether the SDK's white
balance already sits in the raw values, and the SDK's picture at a few white balance values
(`--sweep`) with a raw frame after them, to learn which gain the SDK gives a value. The
agent sets the camera's normal white balance at open; `--wb-r`/`--wb-b` give the values in
force at night instead. The camera's white balance is put back at the end. Nothing is
written but the pictures in `--out`.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image as PILImage

from allskyhub_agent.adapters.asi_sdk import AsiSdk, Control
from allskyhub_agent.adapters.camera import CaptureRequest, Frame
from allskyhub_agent.adapters.zwo import ZwoCamera, ZwoSettings
from allskyhub_agent.core.metering import circle_mask
from allskyhub_agent.detect.hfr import HfrConfig, star_hfr
from allskyhub_agent.process.raw import develop, linear_rgb
from allskyhub_agent.profiles import get_profile
from allskyhub_solve.solve import detect, solve_verdict

LIMIT_PCT = 2.0
MAX_STARS = 5000
SHOWN = (Control.WB_R, Control.WB_B, Control.GAMMA, Control.OFFSET, Control.GAIN)
U8 = npt.NDArray[np.uint8]


def means(image: U8, mask: npt.NDArray[np.bool_]) -> list[float]:
    return [float(image[:, :, c][mask].mean()) for c in range(3)]


def gray(image: U8) -> U8:
    out: U8 = np.asarray(cv2.cvtColor(image, cv2.COLOR_RGB2GRAY), dtype=np.uint8)
    return out


def star_line(image: U8) -> tuple[int, str]:
    """The star count (SPEC §4.15: must not get worse) and how sharp the stars are."""
    g = gray(image)
    n = len(detect(g, MAX_STARS))
    hfr = star_hfr(g, HfrConfig(max_stars=200))
    sharp = f"HFR {hfr.hfr:.2f} px of {hfr.stars}" if hfr is not None else "HFR -"
    return n, f"{n:5d} stars{' (the cap)' if n >= MAX_STARS else ''}, {sharp}"


def solved(image: U8, at: datetime, lat: float | None, lon: float | None) -> str:
    if lat is None or lon is None:
        return "no --lat/--lon: not solved"
    sol, verdict = solve_verdict(gray(image), at, lat, lon)
    if sol is None:
        return f"no solution ({verdict.reason})"
    return f"solved with {sol.stars} stars, rms {sol.rms_deg:.3f}°"


def raw_means(frame: Frame, pattern: int) -> list[float]:
    """The raw values in the image circle as 8 bit, no gain: what the SDK's gains work on."""
    if frame.bayer is None:
        raise SystemExit("the camera gave no raw frame")
    half = linear_rgb(frame.bayer, pattern)
    mask = circle_mask(half.shape[0], half.shape[1], 0.48)
    return [float(half[:, :, c][mask].mean()) / 256.0 for c in range(3)]


def colour_agreement(sdk: U8, bayer: npt.NDArray[np.uint16], pattern: int) -> float:
    """How well red against blue over the sky agrees between the SDK's picture and the raw
    frame (correlation over cells of 48 px): near -1 when red and blue are swapped. The
    channel means alone do not show that (2026-12-27: a white balance fitted to swapped
    channels agreed within 0.5 % under one sky and was 6 % off under another)."""
    half = linear_rgb(bayer, pattern)
    h, w = half.shape[:2]
    mask = circle_mask(h, w, 0.48)
    small = np.asarray(cv2.resize(sdk[: h * 2, : w * 2], (w, h), interpolation=cv2.INTER_AREA))
    cells: list[tuple[float, float]] = []
    for y in range(0, h - 47, 48):
        for x in range(0, w - 47, 48):
            at = np.s_[y : y + 48, x : x + 48]
            if mask[at].all():
                a = [float(small[at][:, :, c].mean()) + 0.5 for c in (0, 2)]
                b = [float(half[at][:, :, c].mean()) + 1.0 for c in (0, 2)]
                cells.append((a[0] / a[1], b[0] / b[1]))
    if len(cells) < 3:
        return 0.0
    r = float(np.corrcoef(np.array(cells).T)[0, 1])
    return r if np.isfinite(r) else 0.0


def main() -> int:
    ap = argparse.ArgumentParser(description="Compare the picture from RAW16 with the SDK's.")
    ap.add_argument("--asi-sdk", type=Path, required=True)
    ap.add_argument("--exposure-s", type=float, default=30.0)
    ap.add_argument("--gain", type=float, default=250.0)
    ap.add_argument("--lat", type=float)
    ap.add_argument("--lon", type=float)
    ap.add_argument("--wb-r", type=int, help="as in the agent's settings; default: the camera's")
    ap.add_argument("--wb-b", type=int)
    ap.add_argument("--sweep", default="62,75,87,99", help="white balance values for the "
                    "SDK's picture, one exposure each and one more; '' leaves it out")  # fmt: skip
    ap.add_argument("--pairs", type=int, default=3, help="raw frames, each between two of "
                    "the SDK's")  # fmt: skip
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    sweep = [int(v) for v in args.sweep.split(",") if v.strip()]

    args.out.mkdir(parents=True, exist_ok=True)
    api = AsiSdk(args.asi_sdk)
    unity_r, unity_b = get_profile("zwo-asi678mc").zwo_wb_unity
    cam = ZwoCamera(api, settings=ZwoSettings(
        wb_r=args.wb_r, wb_b=args.wb_b, wb_unity_r=unity_r, wb_unity_b=unity_b))  # fmt: skip
    cid = cam.info.camera_id
    caps = {c.control: c for c in api.controls(cid)}
    in_force = {c: api.get_control(cid, c) for c in SHOWN if c in caps}
    swept: list[tuple[int, list[float]]] = []
    pairs = max(1, args.pairs)
    lin_after: list[float] | None = None
    try:
        us = round(args.exposure_s * 1e6)
        shots: list[tuple[str, Frame, datetime]] = []
        order = [(f"sdk-{i + 1}", False) for i in range(pairs + 1)]
        for i in range(pairs):
            order.insert(2 * i + 1, (f"raw-{i + 1}", True))
        for label, raw in order:
            at = datetime.now(UTC)
            frame = cam.capture(CaptureRequest(us, args.gain, raw))
            shots.append((label, frame, at))
            PILImage.fromarray(frame.image).save(args.out / f"{label}.jpg", quality=95)
            if frame.bayer is not None:  # for a look at it later, off the camera
                cv2.imwrite(str(args.out / f"{label}-bayer.png"), frame.bayer)
        # Does the SDK's white balance already sit in the raw values? Two short frames.
        short = CaptureRequest(max(1, us // 10), args.gain, raw=True)
        red: list[float] = []
        for factor in (1.0, 1.4):
            cam.set_white_balance(factor, 1.0)
            bayer = cam.capture(short).bayer
            if bayer is None:
                raise SystemExit("the camera gave no raw frame")
            red.append(float(linear_rgb(bayer, cam.bayer)[:, :, 0].mean()))
        # Which gain does the SDK give a white balance value? Its picture at a few values.
        h, w = shots[0][1].image.shape[:2]
        mask = circle_mask(h, w, 0.48)
        for value in sweep:
            for control in (Control.WB_R, Control.WB_B):
                cap = caps.get(control)
                if cap is not None and cap.writable:
                    api.set_control(cid, control, min(cap.max_value, max(cap.min_value, value)))
            got = api.get_control(cid, Control.WB_R)
            frame = cam.capture(CaptureRequest(us, args.gain))
            swept.append((got, means(frame.image, mask)))
            PILImage.fromarray(frame.image).save(args.out / f"sdk-wb{got}.jpg", quality=95)
        if sweep:  # the sky's change over the sweep
            lin_after = raw_means(cam.capture(CaptureRequest(us, args.gain, raw=True)),
                                  cam.bayer)  # fmt: skip
    finally:
        for control in (Control.WB_R, Control.WB_B):
            if control in in_force and caps[control].writable:
                api.set_control(cid, control, in_force[control])
        cam.close()

    by_label = {label: means(frame.image, mask) for label, frame, _ in shots}
    sdks = [m for label, m in by_label.items() if label.startswith("sdk")]
    raws = [m for label, m in by_label.items() if label.startswith("raw")]
    sdk = [sum(m[c] for m in sdks) / len(sdks) for c in range(3)]
    own = [sum(m[c] for m in raws) / len(raws) for c in range(3)]
    drift = [(max(m[c] for m in sdks) - min(m[c] for m in sdks)) / max(1e-6, sdk[c]) * 100
             for c in range(3)]  # fmt: skip
    print(
        f"{w}x{h}, {args.exposure_s:g} s, gain {args.gain:g}, Bayer pattern {cam.bayer} "
        f"(the sensor's {cam.info.bayer}, the camera's flip counted in)"
    )
    print("controls in force (min..max, default):")
    for control, value in in_force.items():
        cap = caps[control]
        print(f"  {control.name:6s} {value:5d}   ({cap.min_value}..{cap.max_value}, {cap.default})")
    print("mean in the image circle (0..255)   red     green   blue")
    print(f"  SDK (RGB24), mean of them       {sdk[0]:7.2f} {sdk[1]:7.2f} {sdk[2]:7.2f}")
    print(f"  agent (from RAW16), mean        {own[0]:7.2f} {own[1]:7.2f} {own[2]:7.2f}")
    diff = [(o - s) / max(1e-6, s) * 100 for o, s in zip(own, sdk, strict=True)]
    print(f"  difference in %                 {diff[0]:+7.2f} {diff[1]:+7.2f} {diff[2]:+7.2f}")
    print(f"  spread of the SDK frames        {drift[0]:7.2f} {drift[1]:7.2f} {drift[2]:7.2f} %")
    print(f"  ratio agent/SDK                 {own[0] / max(1e-6, sdk[0]):7.3f} "
          f"{own[1] / max(1e-6, sdk[1]):7.3f} {own[2] / max(1e-6, sdk[2]):7.3f}")  # fmt: skip
    lins = [raw_means(f, cam.bayer) for _, f, _ in shots if f.bayer is not None]
    lin = [sum(m[c] for m in lins) / len(lins) for c in range(3)]
    print(f"  raw values / 256, no gain       {lin[0]:7.2f} {lin[1]:7.2f} {lin[2]:7.2f}")
    gain = [sdk[c] / max(1e-6, lin[c]) for c in range(3)]
    print(f"  the SDK's gain (SDK / raw)      {gain[0]:7.3f} {gain[1]:7.3f} {gain[2]:7.3f}")
    # Divided by green's, which the SDK leaves alone: the sky's drift drops out.
    for name, c, control in (("red", 0, Control.WB_R), ("blue", 2, Control.WB_B)):
        if control in in_force and gain[c] > 0:
            rel = gain[c] / max(1e-6, gain[1])
            print(f"  {name}: gain / green's {rel:.3f} at value {in_force[control]}, "
                  f"unity {in_force[control] / rel:.1f} (profile: "
                  f"{unity_r if c == 0 else unity_b:g})")  # fmt: skip
    if swept and lin_after is not None:
        mid = [(a + b) / 2 for a, b in zip(lin, lin_after, strict=True)]
        print(f"  raw values / 256 after the sweep {lin_after[0]:6.2f} {lin_after[1]:7.2f} "
              f"{lin_after[2]:7.2f}")  # fmt: skip
        print("the SDK's picture by white balance value (WB_R = WB_B); gain = SDK / raw (mean "
              "of before and after), unity = value / (gain / green's):")  # fmt: skip
        for value, m in swept:
            g = [m[c] / max(1e-6, mid[c]) for c in range(3)]
            u = [value * g[1] / max(1e-6, g[c]) for c in (0, 2)]
            print(f"  value {value:3d}: mean {m[0]:7.2f} {m[1]:7.2f} {m[2]:7.2f}   "
                  f"gain {g[0]:6.3f} {g[1]:6.3f} {g[2]:6.3f}   "
                  f"unity red {u[0]:6.1f} blue {u[1]:6.1f}")  # fmt: skip
    # SPEC §4.15: the star count must not get worse. In the order taken, so the sky's
    # change shows; then each raw frame once more with the edge-aware demosaic.
    print("stars, in the order taken:")
    counts: dict[str, int] = {}
    for label, frame, at in shots:
        counts[label], text = star_line(frame.image)
        print(f"  {label:6s} {text}; {solved(frame.image, at, args.lat, args.lon)}")
    wb = [in_force.get(Control.WB_R, 0) / unity_r or 1.0,
          in_force.get(Control.WB_B, 0) / unity_b or 1.0]  # fmt: skip
    for label, frame, _ in shots:
        if frame.bayer is not None:
            again = develop(frame.bayer, cam.bayer, wb[0], wb[1], edge_aware=True)
            print(f"  {label:6s} {star_line(again)[1]} (edge-aware demosaic)")
    rel: list[float] = []
    for i in range(1, pairs + 1):
        around = (counts[f"sdk-{i}"] + counts[f"sdk-{i + 1}"]) / 2
        rel.append((counts[f"raw-{i}"] - around) / max(1.0, around) * 100)
    sdk_n = [counts[f"sdk-{i}"] for i in range(1, pairs + 2)]
    step = max(abs(a - b) / max(1.0, (a + b) / 2) * 100 for a, b in pairwise(sdk_n))
    print("  raw against the mean of the SDK frames before and after: "
          + ", ".join(f"{r:+.1f} %" for r in rel)
          + f"; mean {sum(rel) / len(rel):+.1f} %; largest step between two SDK frames "
          f"{step:.1f} %")  # fmt: skip
    change = red[1] / max(1e-6, red[0])
    verdict = "the SDK applies it to raw values" if change > 1.2 else "raw values are untouched"
    print(f"raw red with the red white balance x1.4: x{change:.3f} ({verdict})")
    agree = [colour_agreement(shots[i - 1][1].image, f.bayer, cam.bayer)
             for i, (_, f, _) in enumerate(shots) if f.bayer is not None]  # fmt: skip
    print("red against blue over the sky, SDK and raw: correlation "
          + ", ".join(f"{r:+.2f}" for r in agree))  # fmt: skip
    swapped = sum(agree) / len(agree) < -0.5
    if swapped:
        print("RED AND BLUE ARE SWAPPED in the raw frames: the Bayer pattern is wrong")
    ok = all(abs(d) <= LIMIT_PCT for d in diff) and not swapped
    print("means within 2 %, colours not swapped: " + ("yes" if ok else "NO"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
