"""Running ffmpeg for the products below capture (SPEC §5.2).

Products are built while the camera captures: below capture in CPU and disk, and with few
encoder threads, so x264's frames in flight fit a Zero 2 W's 512 MB (allsky-modules#445: a
2 GB Pi 4 swapped for 35 minutes over a timelapse of 3096x2080 frames).
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterable
from pathlib import Path

import numpy as np
import numpy.typing as npt

log = logging.getLogger(__name__)

U8 = npt.NDArray[np.uint8]

BACKGROUND_NICE = 15
ENCODER_THREADS_MAX = 2
# ffmpeg that takes no frame for this long is taken as hung and stopped: a write into its
# full pipe would otherwise block the product worker for ever.
STALL_S = 300.0
# Below this much memory the drawn videos (panorama, starogram) are 1280 px wide, not 1920.
SMALL_MEMORY = 1024 * 1024 * 1024


def background(cmd: list[str]) -> list[str]:
    """``cmd`` behind ``nice`` (15 lower than the agent, at most 19) and ``ionice``'s idle
    class, each only where it is installed."""
    prefix: list[str] = []
    if (ionice := shutil.which("ionice")) is not None:
        prefix += [ionice, "-c", "3"]
    if (nice := shutil.which("nice")) is not None:
        prefix += [nice, "-n", str(BACKGROUND_NICE)]
    return prefix + cmd


def encoder_threads() -> int:
    return max(1, min(ENCODER_THREADS_MAX, os.cpu_count() or 1))


def small_memory(memory_total: int | None) -> bool:
    return memory_total is not None and memory_total < SMALL_MEMORY


def encode(
    frames: Iterable[U8],
    size: tuple[int, int],
    out: Path,
    fps: int,
    crf: int,
    ffmpeg: str,
    stall_s: float = STALL_S,
) -> str | None:
    """H.264 from RGB frames of ``size`` (even width and height) piped into ffmpeg, so no
    frame touches the disk. Returns None on success, else the reason. A watchdog stops
    ffmpeg when no frame got through for ``stall_s`` seconds."""
    exe = shutil.which(ffmpeg)
    if exe is None:
        return "ffmpeg not found"
    w, h = size
    tmp = out.with_name(out.stem + ".tmp.mp4")
    cmd = [
        exe, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-threads", str(encoder_threads()),
        "-movflags", "+faststart", str(tmp),
    ]  # fmt: skip
    written = 0
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(  # noqa: S603
            background(cmd), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err
        )
        stdin = proc.stdin
        if stdin is None:  # never: stdin is a pipe
            proc.kill()
            proc.wait()
            return "ffmpeg without input"
        progress = [time.monotonic()]
        done = threading.Event()
        stalled = threading.Event()

        def watchdog() -> None:
            while not done.wait(min(10.0, stall_s / 4)):
                if time.monotonic() - progress[0] > stall_s:
                    stalled.set()
                    proc.kill()
                    return

        threading.Thread(target=watchdog, name="ffmpeg-watchdog", daemon=True).start()
        try:
            for frame in frames:
                if frame.shape != (h, w, 3):
                    continue
                progress[0] = time.monotonic()
                stdin.write(np.ascontiguousarray(frame).tobytes())
                written += 1
                progress[0] = time.monotonic()
        except BrokenPipeError:
            pass
        except BaseException:
            done.set()
            proc.kill()
            proc.wait()
            tmp.unlink(missing_ok=True)
            raise
        finally:
            done.set()
        with contextlib.suppress(BrokenPipeError):
            stdin.close()
        try:
            code = proc.wait(timeout=3600)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            code = -1
        err.seek(0)
        stderr = err.read().decode(errors="replace").strip()
    if stalled.is_set() or code != 0 or written < 2 or not tmp.exists():
        tmp.unlink(missing_ok=True)
    if stalled.is_set():
        return f"ffmpeg hung (no frame taken for {stall_s:g} s), stopped"
    if code != 0:
        return f"ffmpeg failed (exit {code}): {stderr[-300:]}"
    if written < 2:
        return "fewer than 2 frames"
    if not tmp.exists():
        return f"ffmpeg wrote nothing: {stderr[-300:]}"
    tmp.replace(out)
    return None
