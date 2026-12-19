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
balance already sits in the raw values. Nothing is written but the pictures in `--out`.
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

from allskyhub_agent.adapters.asi_sdk import AsiSdk
from allskyhub_agent.adapters.camera import CaptureRequest, Frame
from allskyhub_agent.adapters.zwo import ZwoCamera, ZwoSettings
from allskyhub_agent.core.metering import circle_mask
from allskyhub_agent.process.raw import linear_rgb
from allskyhub_solve.solve import detect, solve_verdict

LIMIT_PCT = 2.0
U8 = npt.NDArray[np.uint8]


def means(image: U8, mask: npt.NDArray[np.bool_]) -> list[float]:
    return [float(image[:, :, c][mask].mean()) for c in range(3)]


def gray(image: U8) -> U8:
    out: U8 = np.asarray(cv2.cvtColor(image, cv2.COLOR_RGB2GRAY), dtype=np.uint8)
    return out


def stars(image: U8, at: datetime, lat: float | None, lon: float | None) -> str:
    g = gray(image)
    found = len(detect(g, 400))
    if lat is None or lon is None:
        return f"{found} stars (no --lat/--lon: not solved)"
    sol, verdict = solve_verdict(g, at, lat, lon)
    if sol is None:
        return f"{found} stars, no solution ({verdict.reason})"
    return f"{found} stars, solved with {sol.stars} stars, rms {sol.rms_deg:.3f}°"


def main() -> int:
    ap = argparse.ArgumentParser(description="Compare the picture from RAW16 with the SDK's.")
    ap.add_argument("--asi-sdk", type=Path, required=True)
    ap.add_argument("--exposure-s", type=float, default=30.0)
    ap.add_argument("--gain", type=float, default=250.0)
    ap.add_argument("--lat", type=float)
    ap.add_argument("--lon", type=float)
    ap.add_argument("--wb-r", type=int, help="as in the agent's settings; default: the camera's")
    ap.add_argument("--wb-b", type=int)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    cam = ZwoCamera(AsiSdk(args.asi_sdk), settings=ZwoSettings(wb_r=args.wb_r, wb_b=args.wb_b))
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
    finally:
        cam.close()

    h, w = shots[0][1].image.shape[:2]
    mask = circle_mask(h, w, 0.48)
    by_label = {label: means(frame.image, mask) for label, frame, _ in shots}
    sdk = [(a + b) / 2 for a, b in zip(by_label["sdk-1"], by_label["sdk-2"], strict=True)]
    own = by_label["raw"]
    drift = [abs(a - b) / max(1e-6, (a + b) / 2) * 100 for a, b
             in zip(by_label["sdk-1"], by_label["sdk-2"], strict=True)]  # fmt: skip
    print(f"{w}x{h}, {args.exposure_s:g} s, gain {args.gain:g}, Bayer pattern {cam.info.bayer}")
    print("mean in the image circle (0..255)   red     green   blue")
    print(f"  SDK (RGB24), mean of two        {sdk[0]:7.2f} {sdk[1]:7.2f} {sdk[2]:7.2f}")
    print(f"  agent (from RAW16)              {own[0]:7.2f} {own[1]:7.2f} {own[2]:7.2f}")
    diff = [(o - s) / max(1e-6, s) * 100 for o, s in zip(own, sdk, strict=True)]
    print(f"  difference in %                 {diff[0]:+7.2f} {diff[1]:+7.2f} {diff[2]:+7.2f}")
    print(f"  drift between the two SDK frames {drift[0]:6.2f} {drift[1]:7.2f} {drift[2]:7.2f} %")
    print(f"  ratio agent/SDK (for WB_UNITY)  {own[0] / max(1e-6, sdk[0]):7.3f} "
          f"{own[1] / max(1e-6, sdk[1]):7.3f} {own[2] / max(1e-6, sdk[2]):7.3f}")  # fmt: skip
    for label, frame, at in shots:
        print(f"  {label}: {stars(frame.image, at, args.lat, args.lon)}")
    change = red[1] / max(1e-6, red[0])
    verdict = "the SDK applies it to raw values" if change > 1.2 else "raw values are untouched"
    print(f"raw red with the red white balance x1.4: x{change:.3f} ({verdict})")
    ok = all(abs(d) <= LIMIT_PCT for d in diff)
    print("means within 2 %: " + ("yes" if ok else "NO"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
