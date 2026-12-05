"""The contact core of the 2D backend: skfem P2 elasticity + a rigid circle moved quasi-statically along a path.

Validated against beam theory on a cantilever, then against the behaviours a sweep must never fake: sliding friction
that opposes the motion, escape, a jam that never escapes, and a solver that gives up instead of returning garbage.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from shapely.geometry import box

from functional import contact, fe2d, planar

E_MPA, NU = 3300.0, 0.3
LENGTH, THICK = 20.0, 2.0
I_BEAM = THICK**3 / 12.0  # per unit width


def beam(h: float = 0.5, plane: str = "stress") -> fe2d.Solid:
    mesh = planar.triangulate(box(0.0, 0.0, LENGTH, THICK), h)
    return fe2d.Solid(
        mesh,
        modulus_mpa=E_MPA,
        poisson=NU,
        plane=plane,
        clamp=lambda xy: xy[:, 0] < 1e-9,
    )


def push_up(
    solid: fe2d.Solid, at: float, depth: float, steps: int = 8, **kw: float
) -> contact.SweepResult:
    """A circle of radius 3 below the beam, touching at x = `at`, then pushed up by `depth` mm."""
    s = np.linspace(0.0, depth, steps + 1)
    return contact.sweep(
        solid,
        centre=(at, -3.0),
        radius=3.0,
        direction=(0.0, 1.0),
        s_values=s,
        friction=0.0,
        **kw,
    )


def test_a_cantilever_pushed_at_its_far_end_follows_beam_theory() -> None:
    a, depth = 19.0, 0.1
    res = push_up(beam(), a, depth)
    assert res.failure is None and not res.escaped
    expected = (
        3.0 * E_MPA * I_BEAM * depth / a**3
    )  # N per mm of width: F = 3 E I delta / a^3
    assert res.force[-1] == pytest.approx(expected, rel=0.05)
    assert res.force[1:].min() > 0.0 and np.all(
        np.diff(res.force) >= -1e-9
    )  # monotonic: linear elasticity


def test_plane_strain_is_stiffer_than_plane_stress_by_one_over_one_minus_nu_squared() -> (
    None
):
    stress = push_up(beam(plane="stress"), 19.0, 0.1).force[-1]
    strain = push_up(beam(plane="strain"), 19.0, 0.1).force[-1]
    assert strain / stress == pytest.approx(1.0 / (1.0 - NU**2), rel=0.03)


def test_the_peak_strain_matches_the_bending_moment_away_from_the_clamp_and_the_contact() -> (
    None
):
    a, depth = 19.0, 0.1
    res = push_up(beam(h=0.4), a, depth)
    xy, eps = beam(h=0.4).strain_field(res.u_final)
    band = np.abs(xy[:, 0] - 5.0) < 0.15
    moment_strain = (
        res.force[-1] * (a - 5.0) * (THICK / 2.0) / (E_MPA * I_BEAM)
    )  # eps = M c / (E I) at x = 5
    assert eps[band].max() == pytest.approx(moment_strain, rel=0.05)


def test_the_force_is_mesh_converged_within_three_percent() -> None:
    coarse = push_up(beam(h=0.6), 19.0, 0.1).force[-1]
    fine = push_up(beam(h=0.3), 19.0, 0.1).force[-1]
    assert abs(coarse - fine) / fine < 0.03


def slide_out(
    mu: float, *, depth: float = 0.05, solid: fe2d.Solid | None = None, **kw: float
) -> contact.SweepResult:
    """A radius-3 circle held `depth` mm into the underside of the beam, dragged from x = 10 out past the free end."""
    s = np.arange(0.0, 14.0, 0.05)
    return contact.sweep(
        solid or beam(),
        centre=(10.0, -3.0 + depth),
        radius=3.0,
        direction=(1.0, 0.0),
        s_values=s,
        friction=mu,
        **kw,
    )


def test_kinetic_friction_opposes_the_motion_and_scales_with_the_normal_force() -> None:
    free, rough = slide_out(0.0), slide_out(0.3)
    assert free.failure is None and rough.failure is None
    k = (
        3.0 * E_MPA * I_BEAM / 10.0**3
    )  # N/mm of beam stiffness at the first contact point x = 10
    normal = k * 0.05
    assert rough.normal[1] == pytest.approx(normal, rel=0.08)
    assert rough.force[1] == pytest.approx(
        0.3 * rough.normal[1], rel=0.15
    )  # friction dominates the push-out force
    assert rough.force[1] > free.force[1] + 0.2 * rough.normal[1]
    assert (
        rough.force.max() > free.force.max()
    )  # the same geometry costs more to drag out when it grips


def test_a_circle_that_slides_off_the_end_escapes_and_the_sweep_says_where() -> None:
    res = slide_out(0.3)
    assert res.escaped and res.escape_s is not None and 9.0 < res.escape_s < 12.5
    assert res.normal[-1] == 0.0 and res.active[-1] == 0


def test_a_circle_pushed_into_the_beam_never_escapes_and_is_not_reported_as_released() -> (
    None
):
    res = push_up(beam(), 19.0, 3.0, steps=30)
    assert not res.escaped and res.escape_s is None and res.failure is None
    assert res.force[-1] > 2.0 and res.active[-1] > 0


def test_a_sweep_stops_when_the_strain_limit_is_passed() -> None:
    res = push_up(beam(), 19.0, 3.0, steps=60, stop_strain=0.02)
    assert res.stopped == "strain" and res.s[-1] < 3.0 and res.strain[-1] >= 0.02


def test_a_solver_that_runs_out_of_iterations_reports_non_convergence() -> None:
    res = slide_out(0.3, max_iter=1)
    assert (
        res.failure == "NON_CONVERGENCE"
        and res.failed_s is not None
        and not res.escaped
    )


def test_every_step_satisfies_the_contact_conditions() -> None:
    solid = beam()
    res = slide_out(0.3, solid=solid)
    assert (
        res.max_penetration_mm < 2e-5
    )  # the deformed boundary never sits inside the circle
    assert np.all(res.normal >= 0.0)
    assert not math.isnan(float(res.force.sum()))
