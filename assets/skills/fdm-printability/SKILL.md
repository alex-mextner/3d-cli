---
name: fdm-printability
description: Design-for-printability rules for FDM parts. Use when designing or reviewing any 3D-printable part — checking wall thickness, overhangs, bridges, holes, clearances, text, orientation, and warping before exporting an STL. Run the checklist before finalizing any part.
allowed-tools:
  - Read
  - Glob
---

# FDM Printability

Run this before exporting any STL. Imperative checklist first, numbers below, instant-fail list last.

The numbers assume the **project's printer + material** (see `3d.yaml` →
`project.printer` / `project.material`, resolved against `printers.yaml` / `materials.yaml`).
The defaults below are tuned for a **Bambu Lab A1** (0.4mm nozzle, textured PEI, open frame,
256³ build) in **PETG** — adjust per your own printer/material if they differ.

---

## Pre-export checklist

Walk every item. Each maps to a number in the tables below.

- [ ] **Walls ≥ 1.2mm** (3 perimeters @ 0.42 line). Structural/loaded walls ≥ 1.5mm. Absolute floor 0.8mm (2 perimeters) — only for non-loaded cosmetic walls.
- [ ] **Min feature / rib / boss ≥ 1.0mm**, ribs ≥ 1.5mm. Nothing thinner than a single 0.42mm line survives.
- [ ] **Overhangs ≤ 45°** from vertical, or chamfer/support them. PETG sags worse than PLA — for PETG treat 45° as a hard limit, add support beyond ~40°.
- [ ] **Bridges ≤ 10mm** unsupported (universal). **For PETG keep ≤ 5mm** or add support — PETG bridges poorly.
- [ ] **Holes ≥ 1.0mm** diameter. Vertical (axis = Z) print round; **horizontal holes print undersized and oval** — oversize them by ~0.1–0.2mm or ream/drill after.
- [ ] **Elephant foot**: add a 0.4–0.6mm × 45° chamfer on every edge touching the bed, OR rely on slicer elephant-foot compensation (~0.1–0.2mm). First-layer edges bulge outward.
- [ ] **Signed fits**: record clearance per side and local interference separately. Positive clearance is a gap; negative clearance is interference. Do not call a positive gap a retaining press fit. Use the project's printer/material calibration and physical feedback; near-zero body clearance plus local ribs is a different mechanism from a loose body with flexible tabs.
- [ ] **Text/embossing ≥ 1.0mm** stroke width and ≥ 1.0mm height/depth. Smaller blurs into the line width.
- [ ] **Orientation set for load**: Z layer adhesion is the weak axis. Orient so working/tension loads run **in-plane (X/Y)**, not across layers. Levers, hooks, snap arms: lay the load path flat.
- [ ] **Warping**: large flat footprints lift at corners on an open-frame printer. Add a brim or bed glue; keep big flat bottoms off long thin spans.
- [ ] **PETG release, not adhesion**: PETG sticks TOO hard to smooth PEI and can rip the plate. Use the **textured** PEI plate, or glue stick as a **release** layer on smooth PEI. Never bare smooth PEI with PETG.
- [ ] **Dry the PETG** if it has sat out (hygroscopic): bed-dry 80°C/12h or oven 65°C/8h. Wet PETG = stringing, popping, weak layers.
- [ ] **Manifold**: closed solids, no zero-thickness shells, no negative walls. Run `3d check` (or `3d export`, which validates geometry on the way out).

---

## Universal FDM numbers

| Constraint | Value | Note |
|---|---|---|
| Min wall (structural) | **1.2mm** | 3 perimeters @ 0.42 line ≈ 1.26mm |
| Min wall (recommended for loaded) | 1.5mm | safety margin |
| Min wall (absolute floor) | 0.8mm | 2 perimeters, cosmetic only |
| Min feature / detail | 1.0mm | ≈ 2–3 line widths |
| Min rib | 1.5mm | |
| Overhang limit | 45° from vertical | beyond → support/chamfer |
| Max bridge (reliable) | 10mm | universal |
| Min hole diameter | 1.0mm | below this loses round shape |
| Vertical hole | prints round | axis along Z |
| Horizontal hole | undersized + oval | oversize ~0.1–0.2mm or ream |
| Elephant-foot chamfer | 0.4–0.6mm @ 45° | on bed-touching edges |
| Clearance — sliding/loose | **0.2mm per side** | moving parts |
| Clearance — close assembly | **0.1mm per side** | nominal gap only; does not establish retention |
| Clearance — snap-fit / mating | **0.3mm per side** | assemble/disassemble |
| Snap-fit min thickness | 1.0mm | at thinnest point |
| Text/emboss min stroke | 1.0mm width, 1.0mm height/depth | |
| Corner/edge radius (inner) | = nozzle (0.4mm) | nozzle can't make sharp inside corners |
| Weak axis | Z (between layers) | orient loads in X/Y |

## Bambu A1 specifics (default printer)

| Parameter | Value |
|---|---|
| Default nozzle | 0.4mm (options: 0.2 / 0.6 / 0.8mm) |
| Build volume | 256 × 256 × 256 mm |
| Default line width | 0.42mm outer / 0.45mm inner (0.4 nozzle) |
| Recommended layer height | 0.2mm |
| Max layer height (0.4 nozzle) | ~0.28mm (≈ 70% of nozzle) |
| Build plate | textured PEI (stock) |
| Frame | open / bed-slinger, not enclosed |
| Enclosure impact | PLA/PETG fine; ABS/ASA warp from drafts |
| AMS | not required (single-spool OK) |

## PETG specifics (default material)

| Parameter | Value |
|---|---|
| Nozzle temp | 230–250°C (A1 generic ~255°C runs well) |
| Bed temp | 70–80°C |
| Part cooling fan | low (~30–50%), NOT full like PLA |
| Recommended layer | 0.15–0.3mm |
| Min wall | 1.2mm (3 perimeters); ≥1.5mm structural |
| Bridging / overhang | worse than PLA → ≤5mm bridge, support past ~40° |
| Layer adhesion | excellent (tough, strong Z for FDM) |
| Stringing/oozing | high → enable retraction, dry filament |
| Hygroscopic | yes → bed-dry 80°C/12h or oven 65°C/8h |
| Bed adhesion | sticks TOO well to smooth PEI → textured plate or glue as **release** |
| Flow ratio | ~0.95 (drop to 0.93–0.94 if clogging) |
| Print speed | ~40–90 mm/s (slow on open-frame A1) |

---

## Quick reject (instant fail — fix before export)

- Wall < 0.8mm anywhere → won't print solid.
- Loaded wall < 1.2mm → too weak.
- Feature / rib / pin < 1.0mm → snaps or doesn't form.
- Unsupported overhang > 45° (PETG: > ~40°) with no support/chamfer → droops.
- Unsupported bridge > 10mm (PETG > 5mm) → sags.
- Hole < 1.0mm → not round / closes up.
- Zero clearance in a print-in-place joint → fused. For separately printed parts, zero/negative clearance requires an explicit fit contract and assembly path; do not assume either successful retention or impossible assembly from that number alone.
- Snap arm / lever with load across Z layers → delaminates. Re-orient.
- Non-manifold / zero-thickness / negative wall → slicer chokes.

---

## Strength gate (load-bearing features)

Printability ≠ strength. For **every load-bearing region of every part**, prove
required-vs-allowable stress before export. PETG is anisotropic — strong in-plane
(~30 MPa), weak across layers (~14 MPa) — so print orientation is part of the check.

- [ ] Each loaded feature has a documented load + direction.
- [ ] Required stress computed (bending `M·c/I`, bearing `F/dt`, shear `F/A`, hoop `pr/t`).
- [ ] Allowable picked by load direction vs layers (XY 30 / Z 14 / shear 18 MPa).
- [ ] SF ≥ 2 static, **≥ 3 impact/cyclic**, ≥ 4 pressure.
- [ ] Print orientation set so the tensile load path is in-plane (XY), not across layers.

Theory + formulas + the anisotropy/orientation reasoning: `references/print-strength.md`.

## Functional covers: check the user's result before slicing

A manifold mesh and a clean slice do not establish coverage or retention. When making a shroud,
lid, cosmetic cap or retrofit cover:

1. Preserve the real mating geometry and the user's coverage requirement. Name the required
   edges, all sides, seating depth and unavoidable occupied ports. Use measured dimensions or
   an identified source model; label approximate geometry and unmeasured dimensions.
2. For a rectangular shroud with a convex/sloped roof, add `covers` to `assembly.yaml` and run
   `3d lint --assembly assembly.yaml --json` (the same gate as `3d assembly check`). See
   `docs/commands/assembly.md`, **Functional cover contracts**. The gate measures complete wall
   bands from the mouth to the roof, actual contact/interference and continuous backing.
   Include `void_seeds` in every separate intended air pocket: closed-front hoods also need
   closed sides/roof. Pin each external mating/port reference with its actual `source_sha256`.
   An enclosing AABB, a declared contact, or a saved PASS is not evidence.
3. Inspect **all four exterior sides, the underside and sections through every retention
   feature** in the actual seated assembly. Compare those images to the user's photograph and
   request. Reject an exposed base edge, an unexplained side window or a floating contact even
   if mesh/printability checks pass. Bound a necessary opening by the real occupying component
   and assembly clearance; do not exempt a broad empty box to make a check pass.
4. State the mechanism accurately. A friction rib needs actual interference and backing; a
   snap needs a positive catch/undercut and a feasible release path. A flat free strip is not a
   latch. Locate friction contacts near a rigid wall/roof root and check the real load path;
   moving them to a flexible free edge can spread the skirt instead of retaining the cap.
5. Declare nominal body clearance, local rib interference, uncertainty, entry chamfers and
   insertion/removal motion separately. Sweep the assembled geometry. Interference in intended
   contact zones does not excuse an unrelated collision along the assembly path.
6. Keep **geometry verified**, **assembly path checked** and **physical fit/retention
   UNVERIFIED** as separate results until the printed parts have actually been tested. Record
   the tested revision, printer/material, seating, removal/holding behavior and observed damage.
   CAD overlap or a hand calculation cannot certify pull-off force or repeated use.
7. Carry the contract into the print project with `3d assembly position ... --3mf ... --yes`.
   Normal preflight rechecks embedded contracts against the actual project meshes and reports
   physical fit separately. On user-reported failure, keep a negative geometry regression and
   update the contract before producing another revision. Do not reuse a previous PASS.

---

## References

- `references/universal-fdm.md` — universal rules, full detail + sources.
- `references/bambu-a1-petg.md` — A1 + PETG specifics, slicer settings + sources.
- `references/print-strength.md` — anisotropic strength theory + per-feature workflow.
