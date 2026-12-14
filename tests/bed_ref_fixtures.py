"""Synthetic frames and devices for the validated-reference tests (no real camera, no printer).

The u1 geometry is the BUNDLED calibration of the Snapmaker U1 (`vision_geometry.bundled_calibration`), so
`bed_in_view` and the plate masks are the real ones: 0.98 of the plate in view at Z 10..12, 0.149 at Z 200,
0.0 at Z 275 (the Z of the 2026-11-30 incident, issue #789). Pixels are numpy arrays drawn here; no
photograph of the owner's printer is copied into the repo.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")

import bed_state as B  # noqa: E402  (needs numpy + OpenCV)
from printer_ops import bed as pbed  # noqa: E402
from printer_ops.devices import Device  # noqa: E402

W, H = B.PROC_W, 270
SNAPSHOT = {"snapshot": "http://127.0.0.1:1/?action=snapshot"}


def u1_device(name: str = "u1", bed: dict[str, Any] | None = None) -> Device:
    return Device(
        name,
        "moonraker",
        "127.0.0.1",
        7125,
        "Snapmaker U1",
        Path("test.yaml"),
        watch={"vision": SNAPSHOT, "bed": {"enabled": True, **(bed or {})}},
    )


def roi_device(name: str = "k1se", roi: Any = None) -> Device:
    roi = roi or [[0.31, 0.48], [0.72, 0.27], [0.92, 0.55], [0.92, 0.97], [0.41, 0.97]]
    return Device(
        name,
        "moonraker",
        "127.0.0.1",
        7125,
        "Creality K1 SE",
        Path("test.yaml"),
        watch={"vision": SNAPSHOT, "bed": {"enabled": True, "roi": roi}},
    )


def bed_cfg(device: Device) -> pbed.BedConfig:
    return pbed.bed_config(device)


def camera(device: Device) -> Any:
    """The camera calibration of `device` (the bundled U1 one); the test fails when there is none."""
    cam = B.camera_model(device, bed_cfg(device))
    assert cam is not None
    return cam


def surface_at(device: Device, z: float) -> Any:
    """The plate surface mask at gcode Z `z` of the 480x270 frame."""
    _, surface, _ = B.build_masks(device, bed_cfg(device), z, (H, W))
    return surface


def plate_frame(
    device: Device, z: float, seed: int = 1, level: int = 120, noise: float = 6.0
) -> Any:
    """A uniform mid-grey scene (the machine around the plate darker) with a textured plate where the camera
    sees it at Z `z`: enough texture for the comparison, no clipped or dark pixels."""
    rng = np.random.default_rng(seed)
    img = np.full((H, W, 3), 60.0, np.float32)
    surface = surface_at(device, z)
    img[surface] = level
    # structure at the scale of the plate's markings and the machine's parts (a camera never sees a flat grey)
    coarse = rng.normal(0.0, 18.0, (H // 10, W // 10, 3)).astype(np.float32)
    img += cv2.resize(coarse, (W, H), interpolation=cv2.INTER_CUBIC)
    img += rng.normal(0.0, noise, img.shape).astype(np.float32)
    # a few markings so a shift of the picture shows
    ys, xs = np.nonzero(surface)
    if len(ys):
        for _ in range(40):
            i = int(rng.integers(0, len(ys)))
            cv2.circle(img, (int(xs[i]), int(ys[i])), 3, (level + 50.0,) * 3, -1)
    return np.clip(img, 0, 255).astype(np.uint8)


def jpeg(img: Any, quality: int = 95) -> bytes:
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    assert ok
    return bytes(buf.tobytes())


def paste(img: Any, mask: Any, colour: tuple[int, int, int]) -> Any:
    """`mask` painted as a printed part: an 8 px checker of `colour` and its complement (layer lines and edges;
    the comparison removes a smooth difference wider than half its 61 px window, as it does for a real part)."""
    out = img.copy()
    yy, xx = np.indices(mask.shape)
    check = ((yy // 8 + xx // 8) % 2).astype(bool)
    other = tuple(255 - c for c in colour)
    out[mask & check] = colour
    out[mask & ~check] = other
    return out


def block(device: Device, z: float, share: float = 0.2) -> Any:
    """A rectangular `part` mask standing on the plate at Z `z`: about `share` of the plate surface."""
    surface = surface_at(device, z)
    ys, xs = np.nonzero(surface)
    cy, cx = int(np.median(ys)), int(np.median(xs))
    side = max(8, int((share * float(surface.sum())) ** 0.5))
    m = np.zeros((H, W), bool)
    m[cy - side // 2 : cy + side // 2, cx - side // 2 : cx + side // 2] = True
    return m & surface
