"""Actual K1 camera regression; private originals are supplied explicitly, never fetched.

The Z/filament values below are controlled replay inputs, not recovered telemetry.
Run with K1_RECORDING_DIR pointing to the two unchanged retained JPEGs. Images stay
out of the public repository; their SHA-256 values identify the reviewed originals.
"""
from __future__ import annotations

import hashlib
import os
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from printer_ops.vision import Frame, FrameScore, PrintContext, VisionMonitor
from vision_quality import QualityConfig, QualityTier

SHA256 = (
    "a115b17b7cc858cd086cde32c646c397a132ae34845128f41ef3a5391ced2a34",
    "77267af9dae15a1393bda2bd3e55f93220727e773b111826f27e5d93f1af257d",
)
FILE = "recorded-gauge.gcode"
ROI = [[0.31, 0.48], [0.72, 0.27], [0.92, 0.55], [0.92, 0.97], [0.41, 0.97]]


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> tuple[list[bytes], list[Any]]:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Offline image regression attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    directory = os.environ.get("K1_RECORDING_DIR")
    if not directory:
        pytest.skip("Private original-camera fixture not supplied: K1_RECORDING_DIR")
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    cv2.setNumThreads(2)
    raw = [(Path(directory) / f"capture-{i}.raw.jpg").read_bytes() for i in range(2)]
    assert tuple(hashlib.sha256(value).hexdigest() for value in raw) == SHA256
    images = [cv2.imdecode(np.frombuffer(value, dtype=np.uint8), cv2.IMREAD_COLOR) for value in raw]
    assert all(image is not None for image in images)
    return raw, images


def tier() -> QualityTier:
    device = SimpleNamespace(name="recorded-k1", model="Creality K1 SE",
                             watch={"bed": {"roi": ROI}}, source="isolated regression fixture")
    return QualityTier(device, QualityConfig())


def test_gantry_and_glare_difference_is_not_deposited_material_proof(
    recorded: tuple[list[bytes], list[Any]],
) -> None:
    _, images = recorded
    quality = tier()
    quality.update(images[0], PrintContext(FILE, 0.2, 100.0, 100.0), 1000.0)
    quality.update(images[1], PrintContext(FILE, 0.4, 100.0, 100.0), 1020.0)
    observed = quality.observation()
    assert observed["presence_observed"] is None, (
        "Real camera appearance changed, but no independent material observation exists"
    )
    assert observed["appearance_changed"] is True
    assert observed["presence_basis"] == "first_layer_comparison"


def test_real_changed_frame_cannot_clear_pending_uncertainty(
    recorded: tuple[list[bytes], list[Any]],
) -> None:
    raw, images = recorded
    quality = tier()
    monitor = VisionMonitor("recorded-k1", lambda _: FrameScore(0.0, q=0.0))
    monitor.set_job("printing", FILE, 0.01, now=1000.0)
    events = []
    for i, image_index in enumerate((0, 0, 1)):
        context = PrintContext(FILE, 0.2 + 0.2 * i, 100.0, 100.0)
        quality.update(images[image_index], context, 1000.0 + 20 * i)
        observation = quality.observation()
        monitor.score = lambda _, observation=observation: FrameScore(0.0, q=0.0, quality=observation)
        monitor.context = context
        monitor.filament_used = float(i)
        events.extend(monitor.step(Frame(1000.0 + 20 * i, raw[image_index], None))[1])
    assert monitor.review_clear_at is None, "Pixel movement must not produce CLEAR"
    assert monitor.review_clear_material_verified is False
    assert monitor._early_layer.evidence()["pending"] is True
    assert not any(event.severity == "critical" for event in events)
