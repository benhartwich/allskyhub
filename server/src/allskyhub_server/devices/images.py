"""Images per device on the file system (SPEC §6.5).

Every image the hub asked for is archived per night:
``<root>/<device>/<night_id>/<variant>/<name>``. ``latest-<variant>.jpg`` is a hard link to
the newest one, so the latest image costs no extra space. Night products (SPEC §5.2) live in
``<root>/<device>/<night_id>/products/<variant>/<name>``. Retention: maintenance.py.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from allskyhub_protocol import EventVariant, FrameVariant

JPEG_MAGIC = b"\xff\xd8\xff"


class ImageStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def _inside(self, device_id: str, path: Path) -> Path:
        """Second line of defence (security review 2026-11-04): a path built from names a
        camera sent never leaves that camera's folder, whatever got past the API."""
        if not path.resolve().is_relative_to((self.root / device_id).resolve()):
            raise ValueError(f"path outside the device folder: {path}")
        return path

    def path(self, device_id: str, variant: FrameVariant) -> Path:
        """The newest image of a device."""
        return self.root / device_id / f"latest-{variant.value}.jpg"

    def frame_path(self, device_id: str, night_id: str, name: str, variant: FrameVariant) -> Path:
        """``night_id`` and ``name`` are validated by the API (no path separators)."""
        return self._inside(device_id, self.root / device_id / night_id / variant.value / name)

    def linear_path(self, device_id: str, night_id: str, name: str) -> Path:
        """A frame's linear file (SPEC §4.15), a PNG next to the other variants."""
        png = Path(name).stem + ".png"
        return self._inside(
            device_id, self.root / device_id / night_id / FrameVariant.LINEAR.value / png
        )

    def save_frame(
        self,
        device_id: str,
        night_id: str,
        name: str,
        variant: FrameVariant,
        data: bytes,
        latest: bool = True,
    ) -> None:
        """Archive the image and, with ``latest``, make it the latest one; atomic for
        readers of both. An older frame fetched for the archive is not the latest."""
        target = self.frame_path(device_id, night_id, name, variant)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".part")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        if not latest:
            return
        newest = self.path(device_id, variant)
        link = newest.with_suffix(".link")
        link.unlink(missing_ok=True)
        os.link(target, link)
        link.replace(newest)

    def render_path(self, device_id: str, job_id: str, suffix: str) -> Path:
        """Roadmap C8; under the device's folder, so removing the camera removes it."""
        return self.root / device_id / "renders" / f"{job_id}{suffix}"

    def product_path(self, device_id: str, night_id: str, name: str, variant: FrameVariant) -> Path:
        """``name`` is one of the fixed product names (PRODUCT_NAMES)."""
        return self._inside(
            device_id, self.root / device_id / night_id / "products" / variant.value / name
        )

    def delete_product(
        self, device_id: str, night_id: str, name: str, variant: FrameVariant
    ) -> None:
        try:
            path = self.product_path(device_id, night_id, name, variant)
        except ValueError:  # a name that never was a file of this camera: nothing to delete
            return
        path.unlink(missing_ok=True)
        for directory in (path.parent, path.parent.parent, path.parent.parent.parent):
            try:
                directory.rmdir()
            except OSError:
                break

    def event_path(
        self, device_id: str, night_id: str, event_id: str, variant: EventVariant
    ) -> Path:
        """``event_id`` matches EVENT_ID_PATTERN (no path separators)."""
        return self._inside(
            device_id,
            self.root / device_id / night_id / "events" / variant.value / f"{event_id}.jpg",
        )

    def save_event(
        self, device_id: str, night_id: str, event_id: str, variant: EventVariant, data: bytes
    ) -> None:
        target = self.event_path(device_id, night_id, event_id, variant)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".part")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def delete_event(
        self, device_id: str, night_id: str, event_id: str, variant: EventVariant
    ) -> None:
        try:
            path = self.event_path(device_id, night_id, event_id, variant)
        except ValueError:  # a name that never was a file of this camera: nothing to delete
            return
        path.unlink(missing_ok=True)
        for directory in (path.parent, path.parent.parent, path.parent.parent.parent):
            try:
                directory.rmdir()
            except OSError:
                break

    def late_path(self, device_id: str, upload_id: str) -> Path:
        """A fireball sent later (SPEC §10.8) while it waits for its check; ``upload_id``
        is a UUID."""
        return self._inside(device_id, self.root / device_id / "late" / f"{upload_id}.jpg")

    def save_late(self, device_id: str, upload_id: str, data: bytes) -> None:
        target = self.late_path(device_id, upload_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, suffix=".part")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            Path(tmp).replace(target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def delete_late(self, device_id: str, upload_id: str) -> None:
        self.late_path(device_id, upload_id).unlink(missing_ok=True)

    def delete_frame(self, device_id: str, night_id: str, name: str, variant: FrameVariant) -> None:
        try:
            if variant is FrameVariant.LINEAR:
                path = self.linear_path(device_id, night_id, name)
            else:
                path = self.frame_path(device_id, night_id, name, variant)
        except ValueError:  # a name that never was a file of this camera: nothing to delete
            return
        path.unlink(missing_ok=True)
        # Drop empty variant and night directories.
        for directory in (path.parent, path.parent.parent):
            try:
                directory.rmdir()
            except OSError:
                break

    def delete_night(self, device_id: str, night_id: str) -> None:
        """Frames, products and event pictures of one night (SPEC §6.3 night_deleted)."""
        shutil.rmtree(self.root / device_id / night_id, ignore_errors=True)

    def delete_device(self, device_id: str) -> None:
        """Everything of a device: latest images and the whole archive."""
        shutil.rmtree(self.root / device_id, ignore_errors=True)


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """Width and height from a JPEG's frame header (SOFn), None when there is none."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        length = int.from_bytes(data[i + 2 : i + 4])
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(data[i + 5 : i + 7])
            width = int.from_bytes(data[i + 7 : i + 9])
            return (width, height) if width and height else None
        i += 2 + length
    return None
