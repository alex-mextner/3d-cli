# Recoverable camera inspection

`3d vision-inspect NAME --offsets 10,40,80,100 --out DIR` plans only.
Add `--yes` to execute. A running print is never moved: `--pause --job EXACT_FILENAME --yes`
explicitly requests a native pause first, waits for its acknowledgement, then checks the
inspection preconditions. It never resumes or cancels a print.

## Requirements

Install `assets/klipper/vision-inspection.cfg` on an idle supported Klipper printer,
with an existing `[save_variables]` and persistent storage. At the very start of the
printer's RESUME and START_PRINT macros (and alternative resume paths), install:

```jinja
{% if printer.save_variables.variables.vi_pending|default(0)|int or printer['gcode_macro _VI_STATE'].active|int %}
    {action_raise_error("Camera inspection/recovery pending; verified return required")}
{% endif %}
```

The CLI verifies executable guards, not comments, and requires transaction-aware firmware.
The K1 installation additionally guards FIRST_FLOOR_RESUME. These guards cover those native
entry points, not arbitrary raw G-code, RESUME_BASE or a deliberately bypassing operator.
Never modify/restart the firmware of a running job to install them.

## Motion and failure contract

All XYZ must be homed and Klipper ready. Offsets are positive Z only, at most 100 mm;
the entire plan is checked against original Z and physical travel before any movement.
There is no homing, XY sweep, extrusion or tool switch. A dedicated saved G-code state
preserves parser/extrusion modes and feed overrides; PAUSE_STATE is never overwritten.
Every firmware movement/check/return is bound to a random transaction identity, so a
competing process cannot return somebody else's inspection.

The host fsyncs a journal before movement and verifies job/progress, offsets, tool and
returned coordinates. The firmware persists its pending flag before saving state and moving.
A camera error still attempts return. A failed/ambiguous return retains a recovery-required
journal. A 45-second firmware watchdog latches a fault and does not automatically clear
or resume. A controller restart retains the persistent pending flag.

On a healthy controller, with the same job/coordinates and no watchdog fault, the owner may
request `VI_RETURN TOKEN=<journal transaction_token>` to finish an interrupted excursion.
After lost homing, controller restart or a watchdog fault, do not fabricate coordinates or
clear vi_pending to bypass the guard: inspect the machine and use an explicitly verified
recovery procedure. There is no blind automatic recovery command.

A successful report proves agreement with firmware telemetry, not encoder-measured physical
position. The printers are not equipped here with an independent position-verification system.
Unseen objects, mechanical skipped steps and arbitrary third-party raw moves cannot be ruled
out by saved G-code state. An unhomed U1 startup dirty-bed pause remains ineligible for motion.

## Evidence

DIR contains original JPEG frames and journal.json with positions, transaction identity,
modal state, errors and restore result. Frames are diagnostics, not empty-bed references.
The optional geometric library only accepts calibrated, sufficiently separated observations
with positive depth and bounded reprojection error; a sparse cloud never certifies empty space.

## Offline image-to-surface pipeline

`3d vision-inspect-analyze JOURNAL --out DIR [--calibration camera.yaml]` reads
three to eight recorded images without contacting any printer. It matches mutual SIFT
features with a ratio check across all views. Repeated, dark or textureless images refuse.
Without calibration, the output is a registration report, not a depth map: stationary
chamber/head features are counted separately from moving features, and the bed stays unknown.

With an explicit camera calibration at the exact image resolution, lens distortion is
removed, recorded bed translation is included, and correspondences are triangulated in
millimetres. Positive depth, at least one degree of parallax, at most two pixels of RMS
reprojection error and bounded bed volume are required. Accepted surfaces are exported to
`surface.ply`; no accepted points means no cloud file. The report keeps hashes and point
quality. The supplied camera calibration still needs independent validation. Sparse points
never prove an empty bed, never create a reference and never authorize resume.
