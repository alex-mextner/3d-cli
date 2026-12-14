"""bed_reference_show.py — pictures of the stored bed references: an overlay of the plate on one reference and a
contact sheet of several (`3d printer bed reference NAME --show [--sheet]`, issue #789).

Local files only (the reference JPEGs and masks of the printer's data dir): no printer, no camera, no network. The raw
reference image is never modified; overlays and sheets are new files.

Overlay: the plate surface the reference was stored with (cyan outline) and, tinted red inside it, the pixels that
cannot carry a change (clipped white or black: `bed_refcheck.extreme`) — where the job watch is blind whatever the
part does. Sheet: one labelled thumbnail per reference (Z, light and whether it was verified, age, status, hash).

Numpy + OpenCV.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import bed_refcheck as RC
import bed_refs

if TYPE_CHECKING:
    from bed_refselect import Entry

STATUS_BGR = {
    bed_refs.VALID: (60, 170, 60),
    bed_refs.UNVALIDATED: (30, 150, 230),
}
OTHER_BGR = (50, 50, 210)
THUMB_W = 320
COLUMNS = 3
BAND_H = 44


def label(entry: Entry, now: float) -> tuple[str, str]:
    """(`Z 10.0 | light on, verified | 12 d`, `valid | 372b25a3`): what a thumbnail says under the picture."""
    m = entry.meta
    age = bed_refs.age_days(float(m.get("ts") or 0.0), now)
    lit = bed_refs.light_verified(
        m.get("light_check") if isinstance(m.get("light_check"), dict) else None
    )
    light = (
        f"light {m.get('light', 'unknown')}{', verified' if lit else ', NOT verified'}"
    )
    when = "age ?" if age is None else f"{age:.0f} d"
    return (
        f"{m.get('kind', '?')} Z {float(m.get('z') or 0.0):.1f} | {light} | {when}",
        f"{entry.assessment.status} | {str(m.get('id', ''))[:8]}",
    )


def _surface(entry: Entry, shape: tuple[int, int]) -> Any:
    import cv2

    stem = entry.path.name[: -len(".jpg")]
    mask = cv2.imread(
        str(entry.path.with_name(stem + ".surface.png")), cv2.IMREAD_GRAYSCALE
    )
    if mask is None:
        return None
    return cv2.resize(mask, (shape[1], shape[0]), interpolation=cv2.INTER_NEAREST) > 0


def _read(entry: Entry) -> Any:
    import cv2

    img = cv2.imread(str(entry.path))
    if img is None:
        raise ValueError(f"{entry.path}: not a readable picture")
    return img


def _text(img: Any, lines: list[str], bottom: bool = False) -> None:
    import cv2

    h = img.shape[0]
    y0 = h - 8 - 18 * (len(lines) - 1) if bottom else 20
    for i, line in enumerate(lines):
        y = y0 + 18 * i
        cv2.putText(
            img, line, (8, y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 0, 0), 3, cv2.LINE_AA
        )
        cv2.putText(
            img,
            line,
            (8, y),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (255, 255, 255),
            1,
            cv2.LINE_AA,
        )


def overlay(entry: Entry, out: Path, now: float) -> Path:
    """Write the overlay of `entry` to `out` (a JPEG) and return it."""
    import cv2

    img = _read(entry)
    surface = _surface(entry, img.shape[:2])
    shown = img.copy()
    if surface is not None:
        dead = RC.extreme(RC.luma(img)) & surface
        tint = shown.copy()
        tint[dead] = (0, 0, 255)
        shown = cv2.addWeighted(tint, 0.5, shown, 0.5, 0)
        contours, _ = cv2.findContours(
            surface.astype("uint8"), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )
        cv2.drawContours(shown, contours, -1, (255, 255, 0), 2)
    first, second = label(entry, now)
    note = (
        "plate outline (cyan); red = clipped/black, cannot show a change"
        if surface is not None
        else "no plate mask stored"
    )
    _text(shown, [first, second, note])
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), shown, [cv2.IMWRITE_JPEG_QUALITY, 90])
    return out


def contact_sheet(entries: list[Entry], out: Path, now: float) -> Path:
    """One labelled thumbnail per reference in a grid, written to `out` (a JPEG)."""
    import cv2
    import numpy as np

    tiles = []
    for e in entries:
        img = _read(e)
        h = max(1, round(img.shape[0] * THUMB_W / img.shape[1]))
        tile = cv2.resize(img, (THUMB_W, h), interpolation=cv2.INTER_AREA)
        band = np.full((BAND_H, THUMB_W, 3), 30, np.uint8)
        _text(band, [*label(e, now)], bottom=True)
        color = STATUS_BGR.get(e.assessment.status, OTHER_BGR)
        tile = np.vstack([tile, band])
        cv2.rectangle(tile, (0, 0), (THUMB_W - 1, tile.shape[0] - 1), color, 3)
        tiles.append(tile)
    if not tiles:
        raise ValueError("no references to put on a sheet")
    height = max(t.shape[0] for t in tiles)
    rows = []
    for i in range(0, len(tiles), COLUMNS):
        row = tiles[i : i + COLUMNS]
        row += [np.zeros((height, THUMB_W, 3), np.uint8)] * (COLUMNS - len(row))
        rows.append(
            np.hstack(
                [np.pad(t, ((0, height - t.shape[0]), (0, 0), (0, 0))) for t in row]
            )
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out), np.vstack(rows), [cv2.IMWRITE_JPEG_QUALITY, 90])
    return out
