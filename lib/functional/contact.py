"""contact.py — quasi-static contact of a rigid circle against a planar elastic body (the heart of the 2D backend).

WHAT: `sweep` moves a rigid circle along a straight path in small steps. At every step it finds the contact forces on
  the boundary nodes of a `fe2d.Solid` that keep the deformed boundary out of the circle: unilateral (a node can only
  be pushed, never pulled), exact (no penalty parameter), with kinetic Coulomb friction that drags the nodes along the
  circle's motion. It records the force the circle needs, the contact forces, the peak strain and whether the circle
  has left the body.
HOW: the body is linear, so only the flexibility matrix G of the candidate nodes (those the circle can reach) is
  needed. Per step: positions are updated from the previous solution, the normals come from them, and the contact
  forces solve a non-negative quadratic program on G (warm-started Lawson-Hanson active set). Friction forces are
  taken from the previous iterate (a fixed point that converges for the friction values of FDM parts; if it does not,
  the step reports NON_CONVERGENCE rather than a guess). Geometry is linear PER STEP: the stiffness is that of the
  undeformed body, positions and normals follow the deformation, so large rotations of an arm are only approximated.
FORCES: per unit thickness (N/mm); the caller multiplies by the width. `force` is the push the circle needs along its
  path (positive = the body resists); `normal` is the sum of the normal contact forces.
STRAIN: the largest absolute in-plane principal strain at the quadrature points, outside `exclusion_mm` of every
  active contact node (a point load on a node makes a strain singularity that is a mesh artefact, not the bending
  strain the permissible-strain criterion is about).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.spatial import cKDTree

from functional.fe2d import Solid

ACTIVE_EPS = 1e-12  # a node carries load above this (N/mm)
PENETRATION_TOL_MM = 1e-4  # a boundary node deeper in the circle than this at a converged step is a failure
SETTLED_STEPS = 3  # steps the circle must stay clear for the sweep to call it escaped


@dataclass
class SweepResult:
    s: Any  # path positions solved (mm)
    force: Any  # N/mm: push the circle needs along its path
    normal: Any  # N/mm: sum of normal contact forces
    strain: Any  # peak |principal| strain outside the contact zone
    active: Any  # number of loaded nodes
    escaped: bool = False
    escape_s: float | None = None
    failure: str | None = None  # NON_CONVERGENCE | CONTACT_MISSED
    failed_s: float | None = None
    stopped: str | None = None  # strain | escaped
    max_penetration_mm: float = 0.0
    u_final: Any = None
    candidates: int = 0
    iterations: int = 0


def _solve_block(a: Any, b: Any) -> Any:
    try:
        return np.linalg.solve(a, b)
    except np.linalg.LinAlgError:
        return np.linalg.lstsq(a, b, rcond=None)[0]


def nonneg_qp(
    a: Any, q: Any, lam0: Any, *, tol: float = 1e-11, max_pivots: int = 2000
) -> tuple[Any, bool]:
    """minimise 1/2 l.A.l + q.l for l >= 0 (A symmetric positive definite), warm-started from `lam0`."""
    k = len(q)
    lam = np.maximum(np.asarray(lam0, dtype=float), 0.0)
    passive = lam > 0.0
    for _ in range(max_pivots):
        lam = _feasible_on(a, q, lam, passive)
        grad = q + a @ lam
        grad[passive] = 0.0
        j = int(np.argmin(grad)) if k else 0
        if k == 0 or grad[j] >= -tol:
            return lam, True
        passive[j] = True
    return lam, False


def _feasible_on(a: Any, q: Any, lam: Any, passive: Any) -> Any:
    """Solve on the passive set, stepping back to the feasible region (and shrinking the set) when a force goes negative."""
    while passive.any():
        idx = np.flatnonzero(passive)
        sol = _solve_block(a[np.ix_(idx, idx)], -q[idx])
        out = np.zeros(len(q))
        if np.all(sol > 0.0):
            out[idx] = sol
            return out
        cur, neg = lam[idx], sol <= 0.0
        alpha = float(np.min(cur[neg] / np.maximum(cur[neg] - sol[neg], 1e-300)))
        out[idx] = cur + alpha * (sol - cur)
        passive[idx[out[idx] <= 1e-14]] = False
        lam = out
    return np.zeros(len(q))


def _unit(v: Any) -> Any:
    return v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-300)


def _friction_dir(n: Any, d: Any) -> Any:
    """Unit tangent along which the circle drags each node: the circle's motion minus its normal part."""
    tang = d[None, :] - (n @ d)[:, None] * n
    mag = np.linalg.norm(tang, axis=1, keepdims=True)
    return np.where(mag > 1e-12, tang / np.maximum(mag, 1e-300), 0.0)


def _candidates(
    nodes_xy: Any, start: Any, end: Any, radius: float, reach: float
) -> Any:
    seg = end - start
    length2 = float(seg @ seg)
    t = (
        np.zeros(len(nodes_xy))
        if length2 == 0.0
        else np.clip(((nodes_xy - start) @ seg) / length2, 0.0, 1.0)
    )
    nearest = start + t[:, None] * seg
    return np.flatnonzero(np.linalg.norm(nodes_xy - nearest, axis=1) <= radius + reach)


def _solve_step(
    g4: Any,
    x0: Any,
    c: Any,
    radius: float,
    d: Any,
    mu: float,
    lam: Any,
    uc: Any,
    max_iter: int,
    tol: float,
) -> tuple[Any, Any, bool, int]:
    """One position of the circle: fixed point on the geometry (normals) and on the friction forces."""
    k = len(lam)
    for it in range(1, max_iter + 1):
        r = x0 + uc - c
        dist = np.linalg.norm(r, axis=1)
        n = r / np.maximum(dist, 1e-300)[:, None]
        fric = mu * lam[:, None] * _friction_dir(n, d) if mu > 0.0 else np.zeros((k, 2))
        u_fric = np.einsum("iajb,jb->ia", g4, fric)
        a = np.einsum("ia,iaj->ij", n, np.einsum("iajb,jb->iaj", g4, n))
        q = (
            (dist - radius)
            - np.einsum("ia,ia->i", n, uc)
            + np.einsum("ia,ia->i", n, u_fric)
        )
        lam_new, ok = nonneg_qp(a, q, lam)
        if not ok:
            return lam, uc, False, it
        u_new = np.einsum("iajb,jb->ia", g4, lam_new[:, None] * n) + u_fric
        moved = float(np.max(np.abs(u_new - uc))) if k else 0.0
        dlam = float(np.max(np.abs(lam_new - lam))) if k else 0.0
        lam, uc = lam_new, u_new
        if moved < tol and dlam < tol * (1.0 + float(np.max(lam, initial=0.0))):
            return lam, uc, True, it
    return lam, uc, False, max_iter


def _penetration(nodes: Any, u: Any, c: Any, radius: float) -> float:
    pos = nodes.xy + np.stack([u[nodes.dofs[:, 0]], u[nodes.dofs[:, 1]]], axis=1)
    return max(0.0, float(radius - np.min(np.linalg.norm(pos - c, axis=1))))


def _peak_strain(solid: Solid, u: Any, active_xy: Any, exclusion_mm: float) -> float:
    xy, eps = solid.strain_field(u)
    if exclusion_mm > 0.0 and len(active_xy):
        eps = eps[cKDTree(active_xy).query(xy)[0] > exclusion_mm]
    return float(eps.max()) if len(eps) else 0.0


class _Escape:
    """The circle has escaped once it touched the body and then stays clear of it for `SETTLED_STEPS` steps."""

    def __init__(self) -> None:
        self.touched = False
        self.run = 0
        self.since: float | None = None

    def update(self, s: float, loaded: bool, clear: bool) -> bool:
        self.touched = self.touched or loaded
        if clear and not loaded:
            self.since = s if self.run == 0 else self.since
            self.run += 1
        else:
            self.run, self.since = 0, None
        return self.touched and self.run >= SETTLED_STEPS


class _Sweep:
    """The state of one sweep: candidate nodes, their flexibility, and the converged solution of the last step."""

    def __init__(
        self,
        solid: Solid,
        centre: Any,
        radius: float,
        direction: Any,
        s_values: Any,
        reach: float,
    ) -> None:
        self.solid, self.radius = solid, radius
        self.d = np.asarray(direction, dtype=float) / np.linalg.norm(direction)
        self.c0 = np.asarray(centre, dtype=float)
        self.nodes = solid.boundary_nodes()
        cand = _candidates(
            self.nodes.xy,
            self.c0 + s_values[0] * self.d,
            self.c0 + s_values[-1] * self.d,
            radius,
            reach,
        )
        self.k = len(cand)
        self.x0 = self.nodes.xy[cand]
        self.flat = self.nodes.dofs[cand].reshape(-1)
        self.g4 = (
            solid.flexibility(self.flat).reshape(self.k, 2, self.k, 2)
            if self.k
            else np.zeros((0, 2, 0, 2))
        )
        self.lam, self.uc = np.zeros(self.k), np.zeros((self.k, 2))

    def step(self, s: float, mu: float, max_iter: int, tol: float) -> tuple[bool, int]:
        c = self.c0 + s * self.d
        self.lam, self.uc, ok, iters = _solve_step(
            self.g4,
            self.x0,
            c,
            self.radius,
            self.d,
            mu,
            self.lam,
            self.uc,
            max_iter,
            tol,
        )
        return ok, iters

    def loads(self, s: float, mu: float) -> Any:
        n = _unit(self.x0 + self.uc - (self.c0 + s * self.d))
        out = self.lam[:, None] * n
        return (
            out + mu * self.lam[:, None] * _friction_dir(n, self.d) if mu > 0.0 else out
        )

    def displacement(self, loads: Any) -> Any:
        if not self.k:
            return np.zeros(self.solid.n_dofs)
        return self.solid.displacement(self.flat, loads.reshape(-1))

    def clear_of_undeformed(self, s: float) -> bool:
        c = self.c0 + s * self.d
        return float(np.min(np.linalg.norm(self.nodes.xy - c, axis=1))) >= self.radius


def sweep(
    solid: Solid,
    *,
    centre: Any,
    radius: float,
    direction: Any,
    s_values: Any,
    friction: float,
    exclusion_mm: float = 0.0,
    stop_strain: float | None = None,
    stop_on_escape: bool = True,
    max_iter: int = 60,
    reach_mm: float = 1.0,
    tol: float = 1e-9,
) -> SweepResult:
    """Move the circle (`centre` at s = 0) along `direction` through `s_values` and solve every position.

    The first position is solved without friction (nothing has moved yet): it is the seat when the sweep starts there.
    """
    s_values = np.asarray(s_values, dtype=float)
    run = _Sweep(solid, centre, radius, direction, s_values, reach_mm)
    res = SweepResult(*(np.zeros(0) for _ in range(5)), candidates=run.k)
    escape = _Escape()
    rows: list[tuple[float, float, float, float, int]] = []
    for idx, s in enumerate(map(float, s_values)):
        mu = friction if idx else 0.0
        ok, iters = run.step(s, mu, max_iter, tol)
        res.iterations = max(res.iterations, iters)
        if not ok:
            res.failure, res.failed_s = "NON_CONVERGENCE", s
            break
        loads = run.loads(s, mu)
        u = run.displacement(loads)
        c = run.c0 + s * run.d
        res.max_penetration_mm = max(
            res.max_penetration_mm, _penetration(run.nodes, u, c, radius)
        )
        if res.max_penetration_mm > PENETRATION_TOL_MM:
            res.failure, res.failed_s = "CONTACT_MISSED", s
            break
        loaded = run.lam > ACTIVE_EPS
        strain = _peak_strain(solid, u, (run.x0 + run.uc)[loaded], exclusion_mm)
        rows.append(
            (
                s,
                float(loads.sum(axis=0) @ run.d),
                float(run.lam.sum()),
                strain,
                int(loaded.sum()),
            )
        )
        res.u_final = u
        if escape.update(s, bool(loaded.any()), run.clear_of_undeformed(s)):
            res.escaped, res.escape_s = True, escape.since
            if stop_on_escape:
                res.stopped = "escaped"
                break
        if stop_strain is not None and strain >= stop_strain:
            res.stopped = "strain"
            break
    _store(res, rows)
    return res


def _store(
    res: SweepResult, rows: list[tuple[float, float, float, float, int]]
) -> None:
    if rows:
        arr = np.array(rows)
        res.s, res.force, res.normal, res.strain = (
            arr[:, 0],
            arr[:, 1],
            arr[:, 2],
            arr[:, 3],
        )
        res.active = arr[:, 4].astype(int)
    if res.failure is not None:
        res.escaped, res.escape_s = False, None
