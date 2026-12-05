# Functional mates: contract + physics-based connection lint (design, 2026-11-30)

> Status (2026-12-05 recovery): the contract parser, geometry/contact solver and unit fixtures below were recovered from the tube-clip-cover worktree. The CLI surface, check/prep wiring, evidence workflow and end-to-end acceptance remain planned. This source recovery does not establish verification or print readiness.

Trigger: a double C-clip for 9 mm and 6 mm tubes passed its snap-strain screen
(`1.5 t delta / L^2 < 2 %`) and still did not hold the tubes. The screen never measured a retention
force. This slice adds a declarative contract and a linter that computes one.

## Surface

- `3d lint --connections PROJECT|functional.yaml [--json] [--no-strict] [--mate NAME] [--use-evidence]
  [--mesh-size MM] [--evidence FILE]`. Exit 0 PASS, 1 FAIL/UNVERIFIED/STALE (strict is the default),
  2 bad contract/input, 127 missing dependency. `--no-strict` still exits 1 on FAIL/STALE; only UNVERIFIED is
  tolerated, and the report says so.
- `3d check` gets a `CONNECTIONS` gate and `3d prep` a `connections` step. Both run the same worker
  (`lib/functional_cli.py` through `cli.pyrun`), so there is one implementation.
- Contract schema `3d.functional/1` (`functional.yaml`), referenced from `3d.yaml` (`functional: FILE`) or found
  next to it. Evidence JSON `verify/functional-evidence.json` (schema `3d.functional/1`, `kind: evidence`).

## Contract (what a mate must state)

`material`, `print.axis`, `assumptions[]`; `parts.<n>.{kind, mesh, mates[]}`;
`counterparts.<n>` = `mesh` OR a `primitive` cylinder with `diameter_mm`, `axis`, `centre_mm`, `source` (a
measurement or URL; a primitive without one is refused) and an optional `tolerance_mm`;
`mates[]` = `{name, part, counterpart, mount, insertion.direction, loads[], limits, friction, fixed,
expected_opening_mm?}`. Kinds that need an attachment (clip, cover, lid, bracket, hook, holder, mount, clamp,
latch, hanger) are a table in `functional/contract.py`; a 3d.yaml part of such a kind (`kind:` key) without
a contract entry or with zero mates is `MISSING_CONTRACT` = FAIL. Every error names its YAML path and the
accepted values (`InvalidArgument`/`InputNotFound`, exit 2).

## Verdicts

PASS / FAIL / UNVERIFIED / STALE per mate; the project verdict is the worst (FAIL > STALE > UNVERIFIED > PASS).
UNVERIFIED = the physics is not supported (mount without a backend, part not prismatic along the tube axis,
print axis not along the extrusion axis, oblique load, non-circular counterpart, contact non-convergence, sweep
that never escapes). It is never a PASS: strict mode exits 1.

## Backends

1. `c_clip`: REDUCED_ORDER_2D_FE_CONTACT. Mid-plane cross-section of the part mesh (trimesh), prismatic check over
   five slices inside a window around the tube, polygon -> Delaunay mesh (boundary spacing + interior lattice),
   area within 1 % of the polygon or UNVERIFIED, skfem P2 vector elasticity (plane stress E for retention, plane
   strain E/(1-nu^2) for insertion), rigid circle moved quasi-statically along the insertion / load direction,
   unilateral node-to-circle contact solved as a linear complementarity problem on the flexibility matrix of the
   contact candidates (no penalty parameter), kinetic Coulomb friction opposing the tube motion (low value for
   retention, high for insertion), geometrically linear per step with positions updated between steps. Output: force-displacement curve,
   peak insertion force, retention (peak extraction resistance until the tube escapes) vs required load x SF, peak
   elastic strain vs permissible strain (`structural.hooks.permissible_strain`), seat gap/interference, mouth width
   measured from the mesh. Axial load (along the tube): friction capacity `mu_lo * sum(N) * width` from the seated
   solution, labelled as such. Width = part extent along the tube axis.
2. `snap_hook`: ANALYTICAL_SCREEN. Barb engagement measured as the overlap depth of the part and counterpart
   meshes (`assembly.overlap`), then `assembly.forces.HookModel` (Bayer closed forms): strain vs permissible,
   pull-off force vs required x SF. Zero engagement = no capture = FAIL.
3. Any other mount string: UNVERIFIED("no physics backend: <mount>").

## Rules that keep the verdict honest

- Opening is measured from the mesh (free passage width along the extraction path). `expected_opening_mm` is only a
  cross-check: a difference above 0.05 mm is a FAIL, mesh wins.
- Evidence carries sha256 of every input mesh, the canonical contract hash and the solver version. `--use-evidence`
  recomputes the hashes and returns STALE on any difference; the default recomputes everything.
- A converged default mesh, plus `--mesh-size`/`--step` for fast tests; the convergence study is recorded in the handoff.

## Limits (stated in every report)

Reduced-order 2D, geometrically linear per step, prismatic parts only, assumed friction, straight prescribed tube
path, no creep/fatigue/temperature, no coupon validation. Method context: Ansys/Continental cantilever snap-fit
workflow (ansys.synopsys.com blog) and the PMC10480677 snap-fit review; neither is reproduced.

## Plan

design -> tests red -> contract parser -> planar geometry -> contact solver -> c_clip verdicts -> evidence ->
snap_hook -> CLI -> check/prep wiring -> example + docs -> issue, commits, PR.
