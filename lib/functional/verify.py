"""verify.py — the physics backends of `3d.functional/1`: one `MateResult` per mate, never a guessed number.

WHAT: `verify_mates(contract, settings, only=...)` runs every mate through the backend its `mount` names:
  - `c_clip`  REDUCED_ORDER_2D_FE_CONTACT: the part's mid-plane section, a rigid circle for the counterpart, P2 elasticity
    with unilateral Coulomb contact (`planar`, `fe2d`, `contact`). Insertion (largest diameter, high friction, plane
    strain), then one extraction sweep per load along the load direction (smallest diameter, low friction, plane
    stress). Retention = the peak force the circle needs to leave. Axial loads: friction capacity of the seated contact.
  - `snap_hook` ANALYTICAL_SCREEN: the barb engagement is measured on the meshes, then the Bayer closed forms.
  - any other mount: UNVERIFIED("no physics backend: <mount>").
WHY: the screen that passed the weak tube clip measured a strain, not a force. Every FAIL here names the computed and
  the required number; every case outside the model raises `Unsupported` and becomes UNVERIFIED (never PASS).
UNITS: mm, N, MPa; the 2D solver works per mm of width, `_n` values are multiplied by the part's extent along the tube.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

import numpy as np
import trimesh

from functional import contact, material, planar
from functional.contract import (
    FunctionalContract,
    MateContract,
)
from functional.fe2d import Solid
from functional.model import (
    MateResult,
    Settings,
    Unsupported,
    fail,
    unverified,
)

METHOD_2D = "REDUCED_ORDER_2D_FE_CONTACT"
METHOD_HOOK = "ANALYTICAL_SCREEN"
AXIS_TOL = 1e-3  # |cos| of a direction to the tube axis: parallel above 1 - this, perpendicular below this
OPENING_TOLERANCE_MM = 0.05
CONTACT_CLEARANCE_MM = 0.3  # a sweep starts this far from the part
SEAT_FORCE_EPS_N = 0.05  # a seating force below this (N) is noise, not a pull-in
LIMITATIONS = (
    "REDUCED-ORDER 2D plane model of a prismatic part, not full 3D nonlinear FEA",
    "geometrically linear within each step (positions and normals follow the deformation between steps)",
    "friction coefficients are the contract's assumptions; no creep, fatigue or temperature",
    "straight prescribed tube path; no physical coupon validation",
)
HOOK_LIMITATIONS = (
    "ANALYTICAL closed-form cantilever screen (Bayer), not a simulation of the contact",
    "barb engagement is the deepest surface sample of the counterpart inside the part mesh",
)


def verify_mates(
    contract: FunctionalContract,
    settings: Settings | None = None,
    only: tuple[str, ...] | None = None,
) -> list[MateResult]:
    """Results for every mate of the contract (or the named ones, in contract order)."""
    settings = settings or Settings()
    for name in only or ():
        contract.mate(
            name
        )  # unknown names raise InvalidArgument naming the accepted ones
    selected = [m for m in contract.mates if only is None or m.name in only]
    return [verify_mate(contract, m, settings) for m in selected]


def verify_mate(
    contract: FunctionalContract, mate: MateContract, settings: Settings
) -> MateResult:
    t0 = time.perf_counter()
    res = MateResult(mate.name, mate.part, mate.counterpart, mate.mount)
    res.assumptions = list(contract.assumptions)
    try:
        if mate.mount == "c_clip":
            res.method = METHOD_2D
            res.limitations = list(LIMITATIONS)
            _c_clip(contract, mate, settings, res)
        elif mate.mount == "snap_hook":
            res.method = METHOD_HOOK
            res.limitations = list(HOOK_LIMITATIONS)
            _snap_hook(contract, mate, res)
        else:
            res.reasons.append(
                unverified("UNSUPPORTED_MOUNT", f"no physics backend: {mate.mount}")
            )
    except Unsupported as exc:
        res.evaluated = False
        res.reasons.append(unverified(exc.code, exc.text))
    res.runtime_s = time.perf_counter() - t0
    return res


# ------------------------------------------------------------------------------------------------- inputs
def _load_mesh(path: Path, what: str) -> trimesh.Trimesh:
    try:
        mesh = trimesh.load(path, force="mesh")
    except Exception as exc:  # unreadable mesh formats raise many types
        raise Unsupported(
            "BAD_MESH", f"{what} {path.name} cannot be read: {exc}"
        ) from exc
    if not isinstance(mesh, trimesh.Trimesh) or len(mesh.faces) == 0:
        raise Unsupported("BAD_MESH", f"{what} {path.name} has no triangles")
    return mesh


def _unit(v: Any) -> Any:
    a = np.asarray(v, dtype=float)
    return a / np.linalg.norm(a)


def _parallel(a: Any, b: Any) -> bool:
    return abs(float(_unit(a) @ _unit(b))) >= 1.0 - AXIS_TOL


def _in_plane(v: Any) -> bool:
    return abs(float(_unit(v)[2])) <= AXIS_TOL


class _Setup:
    """Everything the 2D sweeps share: the part section in the local frame, the circle, the clamp."""

    def __init__(
        self,
        contract: FunctionalContract,
        mate: MateContract,
        settings: Settings,
    ) -> None:
        cp = contract.counterparts[mate.counterpart]
        axis = cp.axis_vector
        self.frame = planar.axis_frame(axis)
        if not _parallel(contract.print_axis, axis):
            raise Unsupported(
                "PRINT_AXIS_MISMATCH",
                "the print axis is not the tube axis: the layers are not in the section plane, so the bending "
                "strength needs the interlayer model the 2D backend does not have",
            )
        part_mesh = self.frame.mesh(
            _load_mesh(contract.part_mesh(mate.part), "the part mesh")
        )
        if cp.primitive is not None:
            local = self.frame.point(cp.primitive.centre_mm)
            self.centre = (float(local[0]), float(local[1]))
            self.nominal = cp.primitive.diameter_mm
            self.circle_rms = 0.0
        else:
            cmesh = contract.counterpart_mesh(mate.counterpart)
            assert cmesh is not None
            local_mesh = self.frame.mesh(_load_mesh(cmesh, "the counterpart mesh"))
            hint = np.asarray(local_mesh.centroid)[:2]
            self.centre, radius, self.circle_rms = planar.counterpart_circle(
                local_mesh, hint
            )
            self.nominal = 2.0 * radius
        self.d_min = self.nominal - cp.tolerance_mm
        self.d_max = self.nominal + cp.tolerance_mm
        self.section = planar.part_section(part_mesh, self.centre, self.nominal / 2.0)
        self.settings = settings
        self.width = self.section.width_mm
        self.mate = mate
        self.fixed_side = None
        if mate.fixed is not None:
            side = self.frame.vector(mate.fixed.side)
            if not _in_plane(side):
                raise Unsupported(
                    "OBLIQUE_FIXED_SIDE",
                    "the fixed side is not perpendicular to the tube axis",
                )
            self.fixed_side = _unit(side)[:2]
        self.polygon = self.section.polygon
        self.tri: planar.TriMesh | None = None

    def direction(self, vec: Any, code: str, what: str) -> Any:
        local = self.frame.vector(vec)
        if not _in_plane(local):
            raise Unsupported(
                code, f"{what} is neither perpendicular nor parallel to the tube axis"
            )
        return _unit(local)[:2]

    def triangles(self) -> planar.TriMesh:
        if self.tri is None:
            self.tri = planar.triangulate(self.polygon, self.settings.element_size_mm)
        return self.tri

    def solid(self, card: material.Card, plane: str) -> Solid:
        assert self.fixed_side is not None and self.mate.fixed is not None
        coords = np.asarray(self.polygon.exterior.coords)
        top = float((coords @ self.fixed_side).max())
        depth = self.mate.fixed.depth_mm
        side = self.fixed_side
        return Solid(
            self.triangles(),
            modulus_mpa=card.e_mpa,
            poisson=card.poisson,
            plane=plane,
            clamp=lambda xy: (xy @ side) >= top - depth - 1e-9,
        )


# ------------------------------------------------------------------------------------------------- sweeps
def _approach(setup: _Setup, seat: Any, d: Any, radius: float) -> float:
    """How far back along -`d` from `seat` a circle is clear of the part by CONTACT_CLEARANCE_MM, and stays clear."""
    boundary = planar._boundary_points(setup.polygon, 0.05)
    rel = boundary - np.asarray(seat)
    reach = float((rel @ -d).max()) + radius + 2.0 * CONTACT_CLEARANCE_MM
    back = np.arange(0.0, max(reach, 1.0) + 0.05, 0.05)
    centres = np.asarray(seat)[None, :] - back[:, None] * d[None, :]
    clear = np.array(
        [
            float(np.min(np.linalg.norm(boundary - c, axis=1)))
            >= radius + CONTACT_CLEARANCE_MM
            for c in centres
        ]
    )
    if not clear[-1]:
        raise Unsupported(
            "NO_APPROACH",
            "the circle cannot be placed clear of the part along the insertion path",
        )
    tail = len(back) - 1
    while tail > 0 and clear[tail - 1]:
        tail -= 1
    return float(back[tail])


def _curve(res: contact.SweepResult, width: float, points: int) -> list[dict[str, Any]]:
    n = len(res.s)
    idx = np.unique(np.linspace(0, n - 1, min(points, n)).astype(int)) if n else []
    s0 = float(res.s[0]) if n else 0.0
    return [
        {
            "s_mm": float(res.s[i]) - s0,
            "force_n": float(res.force[i]) * width,
            "normal_n": float(res.normal[i]) * width,
            "strain": float(res.strain[i]),
        }
        for i in idx
    ]


def _check_sweep(res: contact.SweepResult, what: str) -> None:
    if res.failure is not None:
        raise Unsupported(
            res.failure,
            f"the {what} contact solve failed ({res.failure} at s = {res.failed_s:.3f} mm): no force is reported "
            "rather than a guessed one",
        )
    if len(res.s) == 0:
        raise Unsupported("NO_CONTACT_DATA", f"the {what} sweep produced no steps")


class _Seat:
    """Where a circle of one diameter settles along the insertion line, and the sweep start that leads there."""

    def __init__(
        self,
        start: Any,
        s_eq: float,
        peak_strain: float,
        strain_exceeded: bool = False,
    ) -> None:
        self.peak_strain = (
            peak_strain  # frictionless: a lower bound of the insertion strain
        )
        self.strain_exceeded = strain_exceeded
        self.start = (
            start  # circle centre at the first (clear) position of the insertion path
        )
        self.s_eq = s_eq  # path length from `start` to the equilibrium
        self.centre: Any = None  # filled by `place`

    def place(self, d: Any) -> Any:
        self.centre = self.start + self.s_eq * d
        return self.centre


def _seat(
    setup: _Setup, solid: Solid, d_ins: Any, diameter: float, allow: float
) -> _Seat:
    """The force-free position of the circle on the insertion line.

    A frictionless sweep from clear to the contract's centre gives the force the part exerts along the path. After the
    lips are crossed it pulls the circle in (negative); the circle settles where that force returns to zero, i.e. where
    the seat pushes back. A tube cannot be pushed through a back wall it interferes with: the contract's centre is the
    expected seat, the equilibrium is where the physics puts it.
    """
    st = setup.settings
    seat0 = np.asarray(setup.centre)
    back = _approach(setup, seat0, d_ins, diameter / 2.0)
    start = seat0 - back * d_ins
    s = np.arange(0.0, back + 0.5 * st.step_mm, st.step_mm)
    res = contact.sweep(
        solid,
        centre=start,
        radius=diameter / 2.0,
        direction=d_ins,
        s_values=s,
        friction=0.0,
        exclusion_mm=st.element_size_mm,
        stop_on_escape=False,
    )
    _check_sweep(res, "seating")
    force = np.asarray(res.force)
    i_min = int(np.argmin(force))
    s_eq = float(res.s[-1])
    if force[i_min] < -SEAT_FORCE_EPS_N / setup.width:
        later = np.flatnonzero(force[i_min:] >= 0.0)
        if len(later):
            j = i_min + int(later[0])
            f0, f1 = float(force[j - 1]), float(force[j])
            s_eq = float(res.s[j - 1] + (res.s[j] - res.s[j - 1]) * (-f0) / (f1 - f0))
    # strain up to the equilibrium only: beyond it the sweep presses the circle into the back wall, which no hand does
    peak = float(np.max(np.asarray(res.strain)[np.asarray(res.s) <= s_eq + 1e-9]))
    return _Seat(start, s_eq, peak, strain_exceeded=peak > allow * st.strain_abort_factor)


def _insertion(
    setup: _Setup,
    solid: Solid,
    d_ins: Any,
    seat: _Seat,
    allow: float,
    diameter: float,
    mu: float,
) -> contact.SweepResult:
    st = setup.settings
    s = np.append(np.arange(0.0, seat.s_eq, st.step_mm), seat.s_eq)
    res = contact.sweep(
        solid,
        centre=seat.start,
        radius=diameter / 2.0,
        direction=d_ins,
        s_values=s,
        friction=mu,
        exclusion_mm=st.element_size_mm,
        stop_strain=allow * st.strain_abort_factor,
        stop_on_escape=False,
    )
    _check_sweep(res, "insertion")
    return res


def _extraction(
    setup: _Setup,
    solid: Solid,
    seat_centre: Any,
    d_out: Any,
    allow: float,
    d_min: float,
    mu: float,
) -> contact.SweepResult:
    st = setup.settings
    travel = st.travel_factor * d_min
    s = np.arange(0.0, travel + 0.5 * st.step_mm, st.step_mm)
    res = contact.sweep(
        solid,
        centre=seat_centre,
        radius=d_min / 2.0,
        direction=d_out,
        s_values=s,
        friction=mu,
        exclusion_mm=st.element_size_mm,
        stop_strain=allow * st.strain_abort_factor,
        stop_on_escape=True,
    )
    _check_sweep(res, "extraction")
    return res


# ------------------------------------------------------------------------------------------------- c_clip
def _c_clip(
    contract: FunctionalContract,
    mate: MateContract,
    settings: Settings,
    res: MateResult,
) -> None:
    setup = _Setup(contract, mate, settings)
    card = material.resolve(contract.material, contract.base_dir)
    limits = mate.limits
    allow = (
        material.permissible_strain(card, repeated_use=limits.repeated_use)
        * limits.strain_fraction
    )
    res.measured = {
        "tube_diameter_mm": setup.nominal,
        "tube_diameter_min_mm": setup.d_min,
        "tube_diameter_max_mm": setup.d_max,
        "tube_centre_mm": list(setup.centre),
        "width_mm": setup.width,
    }
    res.mesh = {
        "dropped_islands": setup.section.dropped_islands,
        "dropped_area_mm2": setup.section.dropped_area_mm2,
        "prismatic_error": setup.section.prismatic_error,
        "element_size_mm": settings.element_size_mm,
        "step_mm": settings.step_mm,
    }
    res.strain = {"allowable": allow, "peak": 0.0}
    if setup.polygon.is_empty:
        res.measured["capture_interference_mm"] = 0.0
        res.evaluated = True
        res.reasons.append(
            fail(
                "NO_CAPTURE",
                "the part has no material within reach of the counterpart: nothing holds it",
            )
        )
        return
    in_plane_loads = [
        ld for ld in mate.loads if _in_plane(setup.frame.vector(ld.direction))
    ]
    axial_loads = [
        ld
        for ld in mate.loads
        if _parallel(setup.frame.vector(ld.direction), (0, 0, 1))
    ]
    for ld in mate.loads:
        if ld not in in_plane_loads and ld not in axial_loads:
            raise Unsupported(
                "OBLIQUE_LOAD",
                f"load {ld.name} is oblique to the tube axis: the 2D backend judges loads in the section plane "
                "or along the tube only",
            )
    assert mate.insertion_direction is not None
    d_ins = setup.direction(
        mate.insertion_direction, "OBLIQUE_INSERTION", "the insertion direction"
    )
    seat_gap = planar.seat_gap(setup.polygon, setup.centre, setup.d_min / 2.0)
    mouth = planar.free_passage_width(setup.polygon, setup.centre, -d_ins)
    capture = 0.0 if math.isinf(mouth) else setup.d_min - mouth
    res.measured.update(
        seat_gap_mm=seat_gap,
        mouth_width_mm=None if math.isinf(mouth) else mouth,
        capture_interference_mm=capture,
    )
    if capture <= 0.0:
        res.evaluated = True
        res.reasons.append(
            fail(
                "NO_CAPTURE",
                f"the mouth ({'open' if math.isinf(mouth) else f'{mouth:.2f} mm'}) is not narrower than the smallest "
                f"tube ({setup.d_min:.2f} mm): the part does not wrap the counterpart, so nothing retains it",
            )
        )
        return
    if mate.expected_opening_mm is not None and not math.isinf(mouth):
        if abs(mate.expected_opening_mm - mouth) > OPENING_TOLERANCE_MM:
            res.reasons.append(
                fail(
                    "OPENING_MISMATCH",
                    f"the contract states an opening of {mate.expected_opening_mm:.2f} mm but the mesh measures "
                    f"{mouth:.2f} mm: the mesh decides, fix the contract or the model",
                )
            )
    tri = setup.triangles()
    res.mesh.update(
        elements=len(tri.triangles),
        nodes=len(tri.points),
        h_mm=tri.h,
        min_angle_deg=tri.min_angle_deg,
        area_mm2=tri.area,
    )
    peak_strain = 0.0
    # insertion: largest tube, high friction, plane strain (stiffer reading: the force a hand has to find)
    solid_in = setup.solid(card, "strain")
    seat_in = _seat(setup, solid_in, d_ins, setup.d_max, allow)
    if seat_in.strain_exceeded:
        res.strain["peak"] = seat_in.peak_strain
        res.evaluated = True
        res.reasons.append(
            fail(
                "STRAIN_EXCEEDED",
                f"seating the tube strains the part to at least {seat_in.peak_strain * 100:.2f} % even without "
                f"friction (allowable {allow * 100:.2f} %): the arms yield before the tube is seated",
            )
        )
        return
    ins = _insertion(
        setup, solid_in, d_ins, seat_in, allow, setup.d_max, mate.friction.insertion
    )
    peak_ins = float(ins.force.max()) * setup.width
    peak_strain = max(peak_strain, float(ins.strain.max()))
    res.insertion = {
        "peak_force_n": peak_ins,
        "limit_n": limits.max_insertion_force_n,
        "travel_mm": seat_in.s_eq,
        "plane": "strain",
        "friction": mate.friction.insertion,
        "diameter_mm": setup.d_max,
        "curve": _curve(ins, setup.width, settings.curve_points),
    }
    if ins.stopped == "strain":
        res.reasons.append(
            fail(
                "STRAIN_EXCEEDED",
                f"inserting the tube strains the part to {float(ins.strain.max()) * 100:.2f} % "
                f"(allowable {allow * 100:.2f} %): the arms yield before the tube is seated",
            )
        )
    if (
        limits.max_insertion_force_n is not None
        and peak_ins > limits.max_insertion_force_n
    ):
        res.reasons.append(
            fail(
                "INSERTION_FORCE_EXCEEDED",
                f"peak insertion force {peak_ins:.1f} N exceeds the {limits.max_insertion_force_n:g} N budget",
            )
        )
    # extraction: smallest tube, low friction, plane stress (softer reading: the lower bound of the retention)
    solid_out = setup.solid(card, "stress")
    seat_out = _seat(setup, solid_out, d_ins, setup.d_min, allow)
    seat_centre = seat_out.place(d_ins)
    res.measured["seat_gap_mm"] = planar.seat_gap(
        setup.polygon, seat_centre, setup.d_min / 2.0
    )
    res.measured["seat_offset_mm"] = float(
        np.linalg.norm(seat_centre - np.asarray(setup.centre))
    )
    seated_normal: float | None = None
    swept: dict[tuple[float, float], contact.SweepResult] = {}
    for ld in in_plane_loads:
        d_out = setup.direction(ld.direction, "OBLIQUE_LOAD", f"load {ld.name}")
        key = (round(float(d_out[0]), 9), round(float(d_out[1]), 9))
        if key not in swept:
            swept[key] = _extraction(
                setup,
                solid_out,
                seat_centre,
                d_out,
                allow,
                setup.d_min,
                mate.friction.retention,
            )
        ext = swept[key]
        seated_normal = float(ext.normal[0]) * setup.width
        peak_strain = max(peak_strain, float(ext.strain.max()))
        retention = float(ext.force.max()) * setup.width
        required = ld.force_n * limits.safety_factor
        entry = {
            "load": ld.name,
            "direction": list(ld.direction),
            "force_n": ld.force_n,
            "required_n": required,
            "retention_n": retention,
            "safety_factor": retention / ld.force_n,
            "escaped": ext.escaped,
            "escape_mm": ext.escape_s,
            "friction": mate.friction.retention,
            "diameter_mm": setup.d_min,
            "plane": "stress",
            "curve": _curve(ext, setup.width, settings.curve_points),
        }
        res.extraction.append(entry)
        if ext.stopped == "strain":
            res.reasons.append(
                fail(
                    "STRAIN_EXCEEDED",
                    f"pulling the tube out along load {ld.name} strains the part to "
                    f"{float(ext.strain.max()) * 100:.2f} % (allowable {allow * 100:.2f} %)",
                )
            )
        elif not ext.escaped:
            res.reasons.append(
                unverified(
                    "NO_ESCAPE",
                    f"the tube never leaves the part along load {ld.name} within {settings.travel_factor:g} "
                    "diameters: it pushes into the part, which is a wall and not a retention",
                )
            )
        elif retention < required:
            res.reasons.append(
                fail(
                    "RETENTION_BELOW_REQUIRED",
                    f"retention {retention:.2f} N is below the required {required:.2f} N "
                    f"({ld.force_n:g} N x safety factor {limits.safety_factor:g}) for load {ld.name}",
                )
            )
    if axial_loads:
        if seated_normal is None:
            ext0 = _extraction(
                setup,
                solid_out,
                seat_centre,
                -d_ins,
                allow,
                setup.d_min,
                mate.friction.retention,
            )
            seated_normal = float(ext0.normal[0]) * setup.width
        for ld in axial_loads:
            capacity = mate.friction.retention * seated_normal
            required = ld.force_n * limits.safety_factor
            res.axial.append(
                {
                    "load": ld.name,
                    "force_n": ld.force_n,
                    "required_n": required,
                    "capacity_n": capacity,
                    "method": "friction capacity = mu_retention x sum of seated normal forces",
                    "seated_normal_n": seated_normal,
                }
            )
            if capacity < required:
                res.reasons.append(
                    fail(
                        "AXIAL_CAPACITY_BELOW_REQUIRED",
                        f"friction capacity {capacity:.2f} N along the tube is below the required "
                        f"{required:.2f} N for load {ld.name}",
                    )
                )
    res.strain["peak"] = peak_strain
    if peak_strain > allow and not any(
        r.code == "STRAIN_EXCEEDED" for r in res.reasons
    ):
        res.reasons.append(
            fail(
                "STRAIN_EXCEEDED",
                f"peak elastic strain {peak_strain * 100:.2f} % exceeds the allowable {allow * 100:.2f} %",
            )
        )
    res.evaluated = True


# ------------------------------------------------------------------------------------------------- snap_hook
def _barb_engagement(contract: FunctionalContract, mate: MateContract) -> float:
    part = _load_mesh(contract.part_mesh(mate.part), "the part mesh")
    cp = contract.counterparts[mate.counterpart]
    if cp.mesh is not None:
        cmesh = contract.counterpart_mesh(mate.counterpart)
        assert cmesh is not None
        pts = np.asarray(_load_mesh(cmesh, "the counterpart mesh").vertices)
    else:
        assert cp.primitive is not None
        prim = cp.primitive
        axis = _unit(prim.axis)
        frame = planar.axis_frame(axis)
        t = np.linspace(0.0, 2.0 * math.pi, 180, endpoint=False)
        ring = np.column_stack([np.cos(t), np.sin(t)]) * (prim.diameter_mm / 2.0)
        zs = np.linspace(-5.0, 5.0, 11)
        local = np.array([[x, y, z] for z in zs for x, y in ring])
        pts = local @ frame.rotation + np.asarray(prim.centre_mm)
    depth = trimesh.proximity.signed_distance(part, pts)
    return float(max(0.0, np.max(depth)))


def _snap_hook(
    contract: FunctionalContract, mate: MateContract, res: MateResult
) -> None:
    from assembly.forces import HookModel

    hook = mate.hook
    assert hook is not None
    card = material.resolve(contract.material, contract.base_dir)
    allow = (
        material.permissible_strain(card, repeated_use=mate.limits.repeated_use)
        * mate.limits.strain_fraction
    )
    engagement = _barb_engagement(contract, mate)
    res.measured = {"barb_engagement_mm": engagement}
    res.strain = {"allowable": allow, "peak": 0.0}
    res.evaluated = True
    if engagement <= 0.0:
        res.reasons.append(
            fail(
                "NO_CAPTURE",
                "the counterpart does not overlap the part: no barb engagement, nothing is held",
            )
        )
        return
    model = HookModel(
        hook.thickness_mm,
        hook.length_mm,
        hook.width_mm,
        card.e_mpa,
        allow,
        hook.lead_angle_deg,
        hook.retention_angle_deg,
        mate.friction.retention,
    )
    est = model.estimate(engagement)
    if not est.get("available"):
        res.evaluated = False
        res.reasons.append(unverified("HOOK_MODEL_UNAVAILABLE", str(est.get("reason"))))
        return
    res.strain["peak"] = float(est["strain"])
    res.insertion = {
        "peak_force_n": est["push_in_force_n"],
        "limit_n": mate.limits.max_insertion_force_n,
    }
    pull = est["pull_off_force_n"]
    for ld in mate.loads:
        required = ld.force_n * mate.limits.safety_factor
        res.extraction.append(
            {
                "load": ld.name,
                "required_n": required,
                "retention_n": pull,
                "safety_factor": None if pull is None else pull / ld.force_n,
                "note": "no finite pull-off force: the retention face self-locks"
                if pull is None
                else "",
            }
        )
        if pull is not None and pull < required:
            res.reasons.append(
                fail(
                    "RETENTION_BELOW_REQUIRED",
                    f"pull-off force {pull:.2f} N is below the required {required:.2f} N for load {ld.name}",
                )
            )
    if res.strain["peak"] > allow:
        res.reasons.append(
            fail(
                "STRAIN_EXCEEDED",
                f"hook root strain {res.strain['peak'] * 100:.2f} % exceeds the allowable {allow * 100:.2f} %",
            )
        )
    push = est["push_in_force_n"]
    cap = mate.limits.max_insertion_force_n
    if cap is not None and push is not None and push > cap:
        res.reasons.append(
            fail(
                "INSERTION_FORCE_EXCEEDED",
                f"push-in force {push:.1f} N exceeds the {cap:g} N budget",
            )
        )


__all__ = ["verify_mate", "verify_mates"]
