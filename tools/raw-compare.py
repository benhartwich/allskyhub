"""Compares the agent's own 8-bit picture from RAW16 with the ZWO SDK's RGB24 (SPEC §4.15).

The section asks for this on the reference camera before a release takes night frames raw:
the frame means must agree within 2 % per channel, and the plate solve and the star count
must not get worse. Run it at night, with the agent stopped (the camera is exclusive)::

    sudo systemctl stop allskyhub-agent
    uv run python tools/raw-compare.py --asi-sdk /path/libASICamera2.so \\
        --exposure-s 30 --gain 250 --lat 50.04 --lon 10.39 --out /tmp/raw-compare
    sudo systemctl start allskyhub-agent

It takes the SDK's picture, the raw one and the SDK's again (the sky drifts a little), then
two short raw frames with a different red white balance to see whether the SDK's white
balance already sits in the raw values, and the SDK's picture at a few white balance values
(`--sweep`) to learn which gain the SDK gives a value. The camera's white balance is put
back at the end. Nothing is written but the pictures in `--out`.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image as PILImage

from allskyhub_agent.adapters.asi_sdk import AsiSdk, Control
from allskyhub_agent.adapters.camera import CaptureRequest, Frame
from allskyhub_agent.adapters.zwo import ZwoCamera, ZwoSettings
from allskyhub_agent.core.metering import circle_mask
from allskyhub_agent.process.raw import linear_rgb
from allskyhub_solve.solve import detect, solve_verdict

LIMIT_PCT = 2.0
MAX_STARS = 5000
MATCH_PX = 2
SHOWN = (Control.WB_R, Control.WB_B, Control.GAMMA, Control.OFFSET, Control.GAIN)
U8 = npt.NDArray[np.uint8]
Points = npt.NDArray[np.float64]


def means(image: U8, mask: npt.NDArray[np.bool_]) -> list[float]:
    return [float(image[:, :, c][mask].mean()) for c in range(3)]


def gray(image: U8) -> U8:
    out: U8 = np.asarray(cv2.cvtColor(image, cv2.COLOR_RGB2GRAY), dtype=np.uint8)
    return out


def points(image: U8) -> Points:
    return np.asarray(detect(gray(image), MAX_STARS), dtype=np.float64)


def matched(found: Points, reference: Points, shape: tuple[int, int]) -> int:
    """How many of `found` have a star of `reference` within MATCH_PX pixels."""
    near = np.zeros(shape, dtype=np.uint8)
    near[reference[:, 1].astype(np.intp), reference[:, 0].astype(np.intp)] = 1
    k = 2 * MATCH_PX + 1
    near = np.asarray(cv2.dilate(near, np.ones((k, k), np.uint8)), dtype=np.uint8)
    return int(near[found[:, 1].astype(np.intp), found[:, 0].astype(np.intp)].sum())


def solved(image: U8, at: datetime, lat: float | None, lon: float | None) -> str:
    if lat is None or lon is None:
        return "no --lat/--lon: not solved"
    sol, verdict = solve_verdict(gray(image), at, lat, lon)
    if sol is None:
        return f"no solution ({verdict.reason})"
    return f"solved with {sol.stars} stars, rms {sol.rms_deg:.3f}°"


def line_fit(xs: list[float], ys: list[float]) -> tuple[float, float]:
    """Least squares for y = a + b·x."""
    n, mx, my = len(xs), sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / sxx if n > 1 else 0.0
    return my - b * mx, b


def main() -> int:
    ap = argparse.ArgumentParser(description="Compare the picture from RAW16 with the SDK's.")
    ap.add_argument("--asi-sdk", type=Path, required=True)
    ap.add_argument("--exposure-s", type=float, default=30.0)
    ap.add_argument("--gain", type=float, default=250.0)
    ap.add_argument("--lat", type=float)
    ap.add_argument("--lon", type=float)
    ap.add_argument("--wb-r", type=int, help="as in the agent's settings; default: the camera's")
    ap.add_argument("--wb-b", type=int)
    ap.add_argument("--sweep", default="25,50,75", help="white balance values for the SDK's "
                    "picture, one full exposure each; '' leaves the sweep out")  # fmt: skip
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    sweep = [int(v) for v in args.sweep.split(",") if v.strip()]

    args.out.mkdir(parents=True, exist_ok=True)
    api = AsiSdk(args.asi_sdk)
    cam = ZwoCamera(api, settings=ZwoSettings(wb_r=args.wb_r, wb_b=args.wb_b))
    cid = cam.info.camera_id
    caps = {c.control: c for c in api.controls(cid)}
    in_force = {c: api.get_control(cid, c) for c in SHOWN if c in caps}
    swept: list[tuple[int, list[float]]] = []
    try:
        us = round(args.exposure_s * 1e6)
        shots: list[tuple[str, Frame, datetime]] = []
        for label, raw in (("sdk-1", False), ("raw", True), ("sdk-2", False)):
            at = datetime.now(UTC)
            frame = cam.capture(CaptureRequest(us, args.gain, raw))
            shots.append((label, frame, at))
            PILImage.fromarray(frame.image).save(args.out / f"{label}.jpg", quality=95)
        # Does the SDK's white balance already sit in the raw values? Two short frames.
        short = CaptureRequest(max(1, us // 10), args.gain, raw=True)
        red: list[float] = []
        for factor in (1.0, 1.4):
            cam.set_white_balance(factor, 1.0)
            bayer = cam.capture(short).bayer
            if bayer is None:
                raise SystemExit("the camera gave no raw frame")
            red.append(float(linear_rgb(bayer, cam.info.bayer)[:, :, 0].mean()))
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
    finally:
        for control in (Control.WB_R, Control.WB_B):
            if control in in_force and caps[control].writable:
                api.set_control(cid, control, in_force[control])
        cam.close()

    by_label = {label: means(frame.image, mask) for label, frame, _ in shots}
    sdk = [(a + b) / 2 for a, b in zip(by_label["sdk-1"], by_label["sdk-2"], strict=True)]
    own = by_label["raw"]
    drift = [abs(a - b) / max(1e-6, (a + b) / 2) * 100 for a, b
             in zip(by_label["sdk-1"], by_label["sdk-2"], strict=True)]  # fmt: skip
    print(f"{w}x{h}, {args.exposure_s:g} s, gain {args.gain:g}, Bayer pattern {cam.info.bayer}")
    print("controls in force (min..max, default):")
    for control, value in in_force.items():
        cap = caps[control]
        print(f"  {control.name:6s} {value:5d}   ({cap.min_value}..{cap.max_value}, {cap.default})")
    print("mean in the image circle (0..255)   red     green   blue")
    print(f"  SDK (RGB24), mean of two        {sdk[0]:7.2f} {sdk[1]:7.2f} {sdk[2]:7.2f}")
    print(f"  agent (from RAW16)              {own[0]:7.2f} {own[1]:7.2f} {own[2]:7.2f}")
    diff = [(o - s) / max(1e-6, s) * 100 for o, s in zip(own, sdk, strict=True)]
    print(f"  difference in %                 {diff[0]:+7.2f} {diff[1]:+7.2f} {diff[2]:+7.2f}")
    print(f"  drift between the two SDK frames {drift[0]:6.2f} {drift[1]:7.2f} {drift[2]:7.2f} %")
    print(f"  ratio agent/SDK (for WB_UNITY)  {own[0] / max(1e-6, sdk[0]):7.3f} "
          f"{own[1] / max(1e-6, sdk[1]):7.3f} {own[2] / max(1e-6, sdk[2]):7.3f}")  # fmt: skip
    # The raw values themselves, as 8 bit: what the SDK's gains worked on.
    bayer = shots[1][1].bayer
    if bayer is None:
        raise SystemExit("the camera gave no raw frame")
    half = linear_rgb(bayer, cam.info.bayer)
    half_mask = circle_mask(half.shape[0], half.shape[1], 0.48)
    lin = [float(half[:, :, c][half_mask].mean()) / 256.0 for c in range(3)]
    print(f"  raw values / 256, no gain       {lin[0]:7.2f} {lin[1]:7.2f} {lin[2]:7.2f}")
    print(f"  the SDK's gain (SDK / raw)      {sdk[0] / max(1e-6, lin[0]):7.3f} "
          f"{sdk[1] / max(1e-6, lin[1]):7.3f} {sdk[2] / max(1e-6, lin[2]):7.3f}")  # fmt: skip
    if swept:
        print("the SDK's picture by white balance value (WB_R = WB_B), gain = SDK / raw:")
        for value, m in swept:
            g = [m[c] / max(1e-6, lin[c]) for c in range(3)]
            print(f"  value {value:3d}: mean {m[0]:7.2f} {m[1]:7.2f} {m[2]:7.2f}   "
                  f"gain {g[0]:6.3f} {g[1]:6.3f} {g[2]:6.3f}")  # fmt: skip
        xs = [float(value) for value, _ in swept]
        for name, c in (("red", 0), ("blue", 2)):
            a, b = line_fit(xs, [m[c] / max(1e-6, lin[c]) for _, m in swept])
            unity = (1.0 - a) / b if b else float("nan")
            print(f"  {name}: gain = {a:+.4f} {b:+.5f} x value  (gain 1 at value {unity:.1f})")
    found = {label: points(frame.image) for label, frame, _ in shots}
    for label, frame, at in shots:
        n = len(found[label])
        capped = " (the cap)" if n >= MAX_STARS else ""
        near = "" if label == "sdk-1" else (
            f", {matched(found[label], found['sdk-1'], (h, w))} of them within "
            f"{MATCH_PX} px of a star in sdk-1")  # fmt: skip
        print(f"  {label}: {n} stars{capped}{near}; {solved(frame.image, at, args.lat, args.lon)}")
    change = red[1] / max(1e-6, red[0])
    verdict = "the SDK applies it to raw values" if change > 1.2 else "raw values are untouched"
    print(f"raw red with the red white balance x1.4: x{change:.3f} ({verdict})")
    ok = all(abs(d) <= LIMIT_PCT for d in diff)
    print("means within 2 %: " + ("yes" if ok else "NO"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
